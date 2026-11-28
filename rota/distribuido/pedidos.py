"""Serviço de Pedidos: dono das notificações, restaurantes, pedidos, trânsito e alertas.

É o `Nucleo` da Entrega 1 SEM a frota (herança): a validação, o cálculo da hora limite, o
monitor de risco, as consultas e a hierarquia de locks são o mesmo código já testado. O que muda:

* a ingestão vem da fila `pedidos.notificacoes` do RabbitMQ (publicada pelo gateway). O
  consumidor é idempotente: a impressão digital decide se a notificação é nova, então reentregas
  e retries de webhook nunca criam pedido duplicado;
* quem escolhe o entregador é o serviço de Frota. Pedidos ANUNCIA o pedido (`pedido.criado` /
  `pedido.recalculado`) e guarda uma CÓPIA de quem é o responsável, atualizada pelos eventos
  `pedido.atribuido` da Frota. A cópia carrega a versão da atribuição: evento que chega fora de
  ordem (versão menor ou igual) é descartado;
* "anúncio" funciona como caixa de saída: broker fora na hora de publicar -> o pedido fica como
  não anunciado e o monitor tenta de novo a cada ciclo;
* confirmar a entrega pergunta à Frota (HTTP, fora de qualquer lock) se aquele entregador é
  mesmo o responsável. A Frota é o ponto de decisão; Pedidos só registra o resultado;
* (entrega final) o estado é PERSISTIDO em SQLite antes de cada ack/resposta e recarregado na
  subida: matar o processo não perde nada (ver persistencia.py);
* (entrega final) o recálculo de todos os pedidos quando o trânsito muda roda em PARALELO, em
  vários processos (ver rota/paralelo.py e `_recalcular_todos` abaixo).

Hierarquia de locks (a da Entrega 1, mais o repositório como folha):
  L1 trânsito (RWLock) -> L2 restaurante -> L4 índices/notificações -> L5 alertas/métricas/relógio
  -> L6 repositório (folha: quem o segura nunca pede outro lock).
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta

from .. import http_api
from ..dominio import (ATRASADO, EM_RISCO, ERRO, NAO_VINCULADA, PROCESSADA, SEM_PEDIDO, Conflito,
                       ErroValidacao, NaoEncontrado, Notificacao, Pedido, Restaurante, Sobrecarga)
from ..http_api import P, rota
from ..nucleo import (_PILULA, Alertas, Nucleo, _iso, _parse_datetime, _texto, impressao_digital,
                      validar_notificacao)
from ..paralelo import CalculadoraParalela
from ..relogio import Relogio, RelogioSimulado
from ..transito import TIPOS_JANELA, Janela, Transito, calcular_hora_limite
from .cliente import ClienteServico
from .mensagens import (FILA_NOTIFICACOES, FILA_PEDIDOS_FROTA, PEDIDO_AGUARDANDO, PEDIDO_ATRIBUIDO,
                        PEDIDO_CRIADO, PEDIDO_RECALCULADO, BrokerIndisponivel, ErroPermanente, Mensagem,
                        id_notificacao, id_pedido)
from .persistencia import Repositorio, de_dict, para_dict

log = logging.getLogger("rota.pedidos")

_DATAS_PEDIDO = ("hora_notificacao", "hora_pronto", "hora_saida", "hora_limite_entrega", "anunciado_limite")
_JANELAS_PEDIDO = ("janelas_consideradas",)
_DATAS_NOTIF = ("hora_notificacao",)


class RelogioSimuladoPersistente(RelogioSimulado):
    """Relógio simulado da demo que sobrevive a um restart do serviço (o tempo não 'volta')."""

    def __init__(self, inicio: datetime) -> None:
        super().__init__(inicio)
        self.ao_mudar = None

    def avancar(self, **delta) -> datetime:
        with self._lock:
            self._agora += timedelta(**delta)
            agora = self._agora
            if self.ao_mudar is not None:
                self.ao_mudar(agora)                 # repositório: folha
        return agora

    def definir(self, agora: datetime) -> None:
        with self._lock:
            self._agora = agora


class AlertasPersistentes(Alertas):
    def __init__(self, repo: Repositorio, capacidade: int = 5000, relogio: Relogio | None = None) -> None:
        super().__init__(capacidade, relogio)
        self._repo = repo
        for a in repo.carregar_alertas(capacidade):
            self._buf.append(a)
            self._seq = max(self._seq, a["seq"])

    def publicar(self, tipo: str, **dados) -> None:
        em = self._relogio.agora().isoformat(timespec="seconds")
        with self._lock:
            self._seq += 1
            alerta = {"seq": self._seq, "tipo": tipo, "em": em, **dados}
            self._buf.append(alerta)
            self._repo.salvar_alerta(self._seq, alerta)   # repositório: folha


class ServicoPedidos(Nucleo):
    def __init__(self, barramento, url_frota: str, relogio: Relogio | None = None, nome: str = "pedidos",
                 consumidores: int = 4, prefetch: int = 10, janela_risco_min: int = 10,
                 intervalo_monitor: float = 1.0, repositorio: Repositorio | None = None,
                 processos_recalculo: int | None = 0, token_interno: str | None = None) -> None:
        # workers=0: não há fila local de ingestão; quem entrega as notificações é o broker
        super().__init__(relogio, workers=0, tamanho_fila=1, janela_risco_min=janela_risco_min,
                         intervalo_monitor=intervalo_monitor)
        self.nome = nome
        self._barramento = barramento
        barramento.metricas = self.metricas          # contadores do barramento entram nas métricas
        self._frota = ClienteServico("frota", url_frota, token=token_interno)
        self._consumidores, self._prefetch = consumidores, prefetch
        self._repo = repositorio
        self._calculadora = CalculadoraParalela(processos_recalculo)
        self.ultimo_recalculo: dict | None = None
        self._lock_contador_recalculo = threading.Lock()
        self._seq_recalculo = 0
        self.recuperado = {"restaurantes": 0, "notificacoes": 0, "pedidos": 0}
        if repositorio is not None:
            self.alertas = AlertasPersistentes(repositorio, relogio=self.relogio)
            self._carregar_estado()

    # ------------------------------------------------------------------ persistência
    def _carregar_estado(self) -> None:
        repo = self._repo
        for d in repo.carregar("restaurante"):
            rid = d["restaurante_id"]
            self._restaurantes[rid] = Restaurante(rid, d["nome"], d["endereco"])
            self._lock_restaurante[rid] = threading.Lock()
        for d in repo.carregar("transito"):
            janelas = tuple(Janela(datetime.fromisoformat(j["inicio"]), datetime.fromisoformat(j["fim"]),
                                   j["tipo"], j["motivo"]) for j in d["janelas"])
            self._transito = Transito(versao=d["versao"], janelas=janelas)
        for d in repo.carregar("notificacao"):
            n = de_dict(Notificacao, d, _DATAS_NOTIF)
            self._notificacoes[n.notificacao_id] = n
            self._por_digital[n.impressao_digital] = n.notificacao_id
        agora = self.relogio.agora()
        for d in repo.carregar("relogio"):
            if isinstance(self.relogio, RelogioSimuladoPersistente):
                self.relogio.definir(datetime.fromisoformat(d["agora"]))
                agora = self.relogio.agora()
        for d in repo.carregar("pedido"):
            p = de_dict(Pedido, d, _DATAS_PEDIDO, _JANELAS_PEDIDO)
            p.nivel_alerta = self._status(p, agora)          # não reemite alertas antigos
            self._pedidos[p.pedido_id] = p
            self._restaurantes[p.restaurante_id].pedido_ids.append(p.pedido_id)
        if isinstance(self.relogio, RelogioSimuladoPersistente):
            self.relogio.ao_mudar = lambda t: repo.salvar("relogio", "agora", {"agora": t.isoformat()})
        self.recuperado = {"restaurantes": len(self._restaurantes), "notificacoes": len(self._notificacoes),
                           "pedidos": len(self._pedidos)}
        if self._pedidos or self._notificacoes:
            log.warning("estado recuperado do disco (%s): %d notificações, %d pedidos, trânsito v%d",
                        repo.caminho, len(self._notificacoes), len(self._pedidos), self._transito.versao)

    def _snap_notif(self, n: Notificacao) -> dict:
        """Chamada com o _notif_lock em mãos: copia o estado para gravar depois de soltar o lock."""
        n.revisao += 1
        return para_dict(n, _DATAS_NOTIF)

    def _gravar_notif(self, snap: dict) -> None:
        if self._repo is not None:
            self._repo.salvar("notificacao", snap["notificacao_id"], snap, snap["revisao"])

    def _gravar_pedido(self, p: Pedido) -> None:
        """Chamada com o L2 do pedido em mãos (o repositório é folha)."""
        if self._repo is not None:
            p.revisao += 1
            self._repo.salvar("pedido", p.pedido_id, para_dict(p, _DATAS_PEDIDO, _JANELAS_PEDIDO), p.revisao)

    def _gravar_transito(self) -> None:
        if self._repo is not None:
            t = self._transito
            self._repo.salvar("transito", "atual", {"versao": t.versao, "janelas": [
                {"inicio": j.inicio.isoformat(), "fim": j.fim.isoformat(), "tipo": j.tipo, "motivo": j.motivo}
                for j in t.janelas]}, t.versao)

    def cadastrar_restaurante(self, dados: dict) -> dict:
        r = super().cadastrar_restaurante(dados)
        if self._repo is not None:
            self._repo.salvar("restaurante", r["restaurante_id"],
                              {k: r[k] for k in ("restaurante_id", "nome", "endereco")})
        return r

    def _marcar_notificacao(self, notif: Notificacao, status: str, pedido_id: str | None = None) -> None:
        with self._notif_lock:
            notif.status, notif.pedido_id = status, pedido_id
            snap = self._snap_notif(notif)
        self._gravar_notif(snap)

    # ------------------------------------------------------------------ ciclo de vida
    def iniciar(self) -> None:
        with self._notif_lock:
            self._aceitando = True
        self._threads = [threading.Thread(target=self._worker_recalculo, name="recalculo", daemon=True),
                         threading.Thread(target=self._loop_monitor, name="monitor", daemon=True)]
        for t in self._threads:
            t.start()
        if self._calculadora.paralela:
            self._calculadora.aquecer()
        if self._pedidos:
            # recálculo pode ter sido interrompido no meio pela queda: uma passada nova acerta tudo
            self._fila_recalculo.put(self._transito.versao)
        self._barramento.consumir(FILA_NOTIFICACOES, self.ao_receber_notificacao,
                                  consumidores=self._consumidores, prefetch=self._prefetch)
        self._barramento.consumir(FILA_PEDIDOS_FROTA, self.ao_evento_frota, consumidores=2,
                                  prefetch=self._prefetch)
        log.info("serviço de pedidos iniciado: %d consumidores de notificações, recálculo com %s",
                 self._consumidores, f"{self._calculadora.processos} processos" if self._calculadora.paralela
                 else "1 processo (sequencial)")

    def parar(self, timeout: float = 10.0) -> None:
        """Para de consumir (a mensagem em curso termina e recebe ack; as não confirmadas voltam
        para a fila no broker), depois drena o recálculo e encerra as threads."""
        with self._notif_lock:
            if not self._aceitando and not self._threads:
                return
            self._aceitando = False
        self._barramento.parar_consumo(timeout)
        self._parar.set()
        self._fila_recalculo.put(_PILULA)
        for t in self._threads:
            t.join(timeout)
        self._threads.clear()
        self._barramento.fechar()
        self._calculadora.fechar()
        if self._repo is not None:
            self._repo.fechar()
        log.info("serviço de pedidos parado")

    def ocioso(self) -> bool:
        """Nada em processamento: nenhuma mensagem sem ack, nenhum recálculo e nenhum anúncio pendente."""
        if self._barramento.em_processamento():
            return False
        with self._fila_recalculo.all_tasks_done:
            if self._fila_recalculo.unfinished_tasks:
                return False
        return self._contar_anuncios_pendentes() == 0

    # ------------------------------------------------------------------ consumidor: notificações
    def ao_receber_notificacao(self, msg: Mensagem) -> None:
        try:
            v = validar_notificacao(msg.dados)       # a fila não é fronteira confiável: valida de novo
        except ErroValidacao as e:
            raise ErroPermanente(f"notificação inválida: {e.mensagem}") from None
        digital = impressao_digital(v["plataforma"], v["numero_pedido"], v["hora_notificacao"], v["descricao"])
        informada = msg.dados.get("impressao_digital")
        if informada is not None and informada != digital:
            raise ErroPermanente("impressão digital não confere com o conteúdo da notificação")
        nid = id_notificacao(digital)
        snap = None
        with self._notif_lock:                        # verificar-e-inserir: mesma seção crítica
            if not self._aceitando:
                raise Sobrecarga("serviço em desligamento")      # exceção comum: volta para a fila
            existente = self._por_digital.get(digital)
            if existente is not None:
                # reentrega do broker (processo caiu antes do ack) não é um novo envio do cliente
                if not msg.reentregue:
                    self._notificacoes[existente].duplicatas_recebidas += 1
                    snap = self._snap_notif(self._notificacoes[existente])
                nova = False
            else:
                notif = Notificacao(nid, digital, v["restaurante_id"], v["numero_pedido"], v["plataforma"],
                                    v["hora_notificacao"], v["descricao"], v["tempo_preparo_min"],
                                    v["distancia_km"], v["prioridade"],
                                    recebida_em=self.relogio.agora().isoformat(timespec="seconds"))
                self._notificacoes[nid] = notif
                self._por_digital[digital] = nid
                nova = True
        if not nova:
            if snap is not None:
                self._gravar_notif(snap)
            self.metricas.inc("notificacoes_duplicadas")
            return
        self.metricas.inc("notificacoes_aceitas")
        try:
            pedido = self._processar(nid)
        except Exception as exc:     # mesmo tratamento do worker da Entrega 1: registra e segue
            log.exception("falha processando %s", nid)
            with self._notif_lock:
                notif.status, notif.erro = ERRO, str(exc)
                snap = self._snap_notif(notif)
            self._gravar_notif(snap)
            self.metricas.inc("notificacoes_com_erro")
            return
        if pedido is not None:
            self._anunciar(pedido)       # depois de gravado: o anúncio nunca fala de algo que não existe no disco

    def _processar(self, notif_id: str) -> Pedido | None:
        """Como o da Entrega 1, mas sem escolher entregador: cria o pedido e o GRAVA (pedido e
        notificação na mesma transação). O anúncio à Frota é feito por quem chamou."""
        with self._notif_lock:
            notif = self._notificacoes[notif_id]
        if notif.tempo_preparo_min is None:
            self._marcar_notificacao(notif, SEM_PEDIDO)
            self.metricas.inc("notificacoes_sem_pedido")
            return None
        with self._indice_lock:
            rest = self._restaurantes.get(notif.restaurante_id)
            rlock = self._lock_restaurante.get(notif.restaurante_id)
        if rest is None:
            self._marcar_notificacao(notif, NAO_VINCULADA)
            self.alertas.publicar("NOTIFICACAO_NAO_VINCULADA", notificacao_id=notif_id,
                                  restaurante_id=notif.restaurante_id)
            self.metricas.inc("notificacoes_nao_vinculadas")
            return None

        with self._transito_rw.leitura():                       # L1
            r = calcular_hora_limite(self._transito, notif.hora_notificacao, notif.tempo_preparo_min,
                                     notif.distancia_km, notif.prioridade)
            with rlock:                                          # L2
                pedido = Pedido(id_pedido(notif.impressao_digital), rest.restaurante_id, notif_id,
                                notif.numero_pedido, notif.plataforma, notif.prioridade,
                                notif.tempo_preparo_min, notif.distancia_km, notif.hora_notificacao,
                                r.hora_pronto, r.hora_saida, r.hora_limite, r.fundamento,
                                r.janelas_consideradas, r.transito_versao)
                pedido.nivel_alerta = self._status(pedido, self.relogio.agora())
                with self._indice_lock:                          # L4
                    self._pedidos[pedido.pedido_id] = pedido
                rest.pedido_ids.append(pedido.pedido_id)
                with self._notif_lock:                           # L4
                    notif.status, notif.pedido_id = PROCESSADA, pedido.pedido_id
                    snap = self._snap_notif(notif)
                if self._repo is not None:
                    with self._repo.transacao():                 # L6: pedido + notificação, tudo ou nada
                        self._gravar_pedido(pedido)
                        self._gravar_notif(snap)
                nivel = pedido.nivel_alerta
        self.metricas.inc("pedidos_criados")
        log.debug("pedido %s criado a partir de %s (limite %s)", pedido.pedido_id, notif_id,
                  _iso(pedido.hora_limite_entrega))
        if nivel in (EM_RISCO, ATRASADO):
            self.alertas.publicar(f"PEDIDO_{nivel}", pedido_id=pedido.pedido_id,
                                  numero_pedido=pedido.numero_pedido,
                                  hora_limite_entrega=_iso(pedido.hora_limite_entrega))
        return pedido

    # ------------------------------------------------------------------ anúncio para a Frota (caixa de saída)
    def _anunciar(self, pedido: Pedido) -> bool:
        rlock = self._lock_restaurante[pedido.restaurante_id]
        with rlock:
            if pedido.entregue_em is not None or pedido.anunciado_limite == pedido.hora_limite_entrega:
                return True
            tipo = PEDIDO_CRIADO if pedido.anunciado_limite is None else PEDIDO_RECALCULADO
            limite = pedido.hora_limite_entrega
            dados = {"pedido_id": pedido.pedido_id, "restaurante_id": pedido.restaurante_id,
                     "numero_pedido": pedido.numero_pedido, "prioridade": pedido.prioridade,
                     "hora_limite_entrega": _iso(limite), "transito_versao": pedido.transito_versao}
        try:
            self._barramento.publicar(tipo, dados, id_mensagem=f"{pedido.pedido_id}:sla:{dados['transito_versao']}")
        except BrokerIndisponivel as e:
            log.warning("não anunciei %s à frota (%s); o monitor tenta de novo", pedido.pedido_id, e)
            self.metricas.inc("anuncios_adiados")
            return False
        with rlock:
            if pedido.hora_limite_entrega == limite:            # não mudou enquanto publicava
                pedido.anunciado_limite = limite
        return True

    def _pendentes_de_anuncio(self) -> list[Pedido]:
        with self._indice_lock:
            return [p for p in self._pedidos.values()
                    if p.entregue_em is None and p.anunciado_limite != p.hora_limite_entrega]

    def _contar_anuncios_pendentes(self) -> int:
        return len(self._pendentes_de_anuncio())

    def anunciar_pendentes(self) -> int:
        enviados = 0
        for p in self._pendentes_de_anuncio():
            if not self._anunciar(p):
                break                     # broker fora: não adianta insistir agora, o próximo ciclo tenta
            enviados += 1
        return enviados

    def executar_monitor(self) -> int:
        emitidos = super().executar_monitor()
        self.anunciar_pendentes()
        return emitidos

    # ------------------------------------------------------------------ trânsito + recálculo PARALELO
    def declarar_janela(self, dados: dict) -> dict:
        inicio = _parse_datetime(dados.get("inicio"), "inicio")
        fim = _parse_datetime(dados.get("fim"), "fim")
        if fim <= inicio or (fim - inicio) > timedelta(hours=6):
            raise ErroValidacao("intervalo inválido (fim > inicio, no máximo 6 horas)")
        tipo = dados.get("tipo")
        if tipo not in TIPOS_JANELA:
            raise ErroValidacao(f"tipo deve ser um de {list(TIPOS_JANELA)}")
        j = Janela(inicio, fim, tipo, _texto(dados, "motivo"))
        with self._transito_rw.escrita():                        # L1 exclusivo
            self._transito = self._transito.com_janela(j)
            versao = self._transito.versao
            self._gravar_transito()                              # gravado antes de responder
            self._fila_recalculo.put(versao)
        self.metricas.inc("transito_atualizacoes")
        self.alertas.publicar("TRANSITO_ATUALIZADO", versao=versao, tipo_janela=tipo, motivo=j.motivo)
        return {"versao": versao, "recalculo": "agendado"}

    def _worker_recalculo(self) -> None:
        """Como o da Entrega 1, mas o item da fila pode pedir um recálculo FORÇADO (de todos os
        pedidos em aberto, mesmo os já na versão atual do trânsito): é o que o benchmark usa
        para medir sempre o mesmo trabalho (POST /api/v1/admin/recalculo)."""
        while True:
            item = self._fila_recalculo.get()
            try:
                if item is _PILULA:
                    return
                self._recalcular_todos(forcar=isinstance(item, tuple) and item[0] == "forcar")
            except Exception:
                log.exception("falha no recálculo")
            finally:
                self._fila_recalculo.task_done()

    def agendar_recalculo_forcado(self, dados: dict) -> dict:
        """Administração/benchmark: troca o número de processos (opcional) e recalcula tudo."""
        processos = dados.get("processos")
        if processos is not None:
            if isinstance(processos, bool) or not isinstance(processos, int) or not 0 <= processos <= 64:
                raise ErroValidacao("'processos' deve ser inteiro entre 0 e 64")
            if processos != self._calculadora.processos:
                antiga, self._calculadora = self._calculadora, CalculadoraParalela(processos)
                antiga.fechar()
                self._calculadora.aquecer()       # subir os processos não entra na medição
        with self._lock_contador_recalculo:
            self._seq_recalculo += 1
            seq = self._seq_recalculo
        self._fila_recalculo.put(("forcar", seq))
        return {"recalculo": "agendado", "seq": seq, "processos": self._calculadora.processos}

    def _recalcular_todos(self, forcar: bool = False) -> int:
        """Três fases, todas sob a LEITURA do trânsito (L1), então ele não muda no meio:

        1. coleta  — restaurante a restaurante, sob o L2, copia as entradas (imutáveis) de cada
                     pedido em aberto calculado com uma versão velha do trânsito;
        2. cálculo — SEM nenhum L2, em paralelo, em vários processos (CalculadoraParalela). É
                     aqui que está quase todo o tempo, e é a parte que escala com os núcleos;
        3. aplicação — de novo sob o L2 de cada restaurante: grava o resultado (memória + disco)
                     e pula quem foi entregue enquanto calculávamos.
        As fases 1 e 3 são sequenciais: são elas que limitam o ganho (lei de Amdahl, doc 09)."""
        t0 = time.perf_counter()
        with self._indice_lock:
            rids = list(self._restaurantes)
        alterados = 0
        with self._transito_rw.leitura():                        # L1
            transito = self._transito
            itens, por_rest = [], {}
            for rid in rids:
                with self._lock_restaurante[rid]:                 # L2
                    for pid in self._restaurantes[rid].pedido_ids:
                        p = self._pedidos_get(pid)
                        if p.entregue_em is None and (forcar or p.transito_versao != transito.versao):
                            itens.append((pid, p.hora_notificacao, p.tempo_preparo_min, p.distancia_km,
                                          p.prioridade))
                            por_rest.setdefault(rid, []).append(pid)
            t1 = time.perf_counter()
            resultados = self._calculadora.calcular(transito, itens)
            t2 = time.perf_counter()
            agora = self.relogio.agora()
            for rid, pids in por_rest.items():
                avisos = []
                with self._lock_restaurante[rid]:                 # L2
                    # um commit por restaurante. Dentro da transação o repositório está travado:
                    # nada aqui pode pedir outro lock (os alertas são publicados depois do commit)
                    with (self._repo.transacao() if self._repo is not None else nullcontext()):
                        for pid in pids:
                            p = self._pedidos_get(pid)
                            if p.entregue_em is not None:
                                continue
                            r = resultados[pid]
                            mudou = r.hora_limite != p.hora_limite_entrega
                            antiga = p.hora_limite_entrega
                            (p.hora_pronto, p.hora_saida, p.hora_limite_entrega, p.fundamento,
                             p.janelas_consideradas, p.transito_versao) = (
                                r.hora_pronto, r.hora_saida, r.hora_limite, r.fundamento,
                                r.janelas_consideradas, r.transito_versao)
                            p.nivel_alerta = self._status(p, agora)
                            if mudou:
                                p.recalculos += 1
                                alterados += 1
                                avisos.append((p.pedido_id, _iso(antiga), _iso(p.hora_limite_entrega)))
                            # grava só o que mudou de verdade (ou tudo, no forçado). Quem só trocou
                            # de transito_versao e ficou com a mesma hora limite não precisa ir ao
                            # disco: se o processo cair, a subida refaz o recálculo (iniciar())
                            if mudou or forcar:
                                self._gravar_pedido(p)
                for pid, de, para in avisos:
                    self.alertas.publicar("PEDIDO_RECALCULADO", pedido_id=pid, de=de, para=para)
        t3 = time.perf_counter()
        self.metricas.inc("pedidos_recalculados", alterados)
        with self._lock_contador_recalculo:
            seq = self._seq_recalculo
        self.ultimo_recalculo = {
            "seq": seq, "forcado": forcar, "transito_versao": transito.versao, "pedidos": len(itens), "alterados": alterados,
            "processos": self._calculadora.processos_para(len(itens)),
            "ms_coleta": round((t1 - t0) * 1e3, 1), "ms_calculo": round((t2 - t1) * 1e3, 1),
            "ms_aplicacao": round((t3 - t2) * 1e3, 1), "ms_total": round((t3 - t0) * 1e3, 1)}
        if itens:
            log.info("recálculo v%d: %d pedidos em %.0f ms (cálculo %.0f ms com %d processo(s))",
                     transito.versao, len(itens), (t3 - t0) * 1e3, (t2 - t1) * 1e3,
                     self.ultimo_recalculo["processos"])
        self.anunciar_pendentes()         # hora limite mudou: a Frota usa isso para ordenar a espera
        return alterados

    # ------------------------------------------------------------------ consumidor: eventos da Frota
    def ao_evento_frota(self, msg: Mensagem) -> None:
        d = msg.dados
        pid = d.get("pedido_id")
        if msg.tipo == PEDIDO_AGUARDANDO:
            self.alertas.publicar("PEDIDO_AGUARDANDO_ENTREGADOR", pedido_id=pid,
                                  restaurante_id=d.get("restaurante_id"))
            return
        if msg.tipo != PEDIDO_ATRIBUIDO:
            raise ErroPermanente(f"tipo de evento inesperado na fila de pedidos: {msg.tipo}")
        versao, eid = d.get("versao"), d.get("entregador_id")
        if not isinstance(pid, str) or not isinstance(eid, str) or isinstance(versao, bool) \
                or not isinstance(versao, int):
            raise ErroPermanente("evento pedido.atribuido malformado")
        try:
            pedido, rlock = self._localizar(pid)
        except NaoEncontrado:
            log.warning("atribuição de um pedido que este serviço não conhece: %s", pid)
            self.metricas.inc("eventos_de_pedido_desconhecido")
            return
        with rlock:
            aplicado = versao > pedido.versao_atribuicao
            if aplicado:
                pedido.versao_atribuicao = versao
                if pedido.entregue_em is None:
                    pedido.entregador_responsavel_id = eid
                self._gravar_pedido(pedido)
        if not aplicado:
            self.metricas.inc("eventos_obsoletos_descartados")
            log.debug("evento obsoleto de %s descartado: v%d <= v%d", pid, versao, pedido.versao_atribuicao)
            return
        self.metricas.inc("atribuicoes_aplicadas")
        log.debug("cópia de %s atualizada: entregador %s (v%d, %s)", pid, eid, versao, d.get("motivo"))
        if d.get("motivo") == "espera":
            self.alertas.publicar("PEDIDO_DESPACHADO", pedido_id=pid, entregador_id=eid)
        elif d.get("motivo") == "redespacho":
            self.alertas.publicar("PEDIDO_REDESPACHADO", pedido_id=pid, de=d.get("de"), para=eid)

    # ------------------------------------------------------------------ comandos
    def confirmar_entrega(self, pedido_id: str, dados: dict) -> dict:
        entregador = _texto(dados, "entregador_id", maximo=64)
        codigo = _texto(dados, "codigo_confirmacao", maximo=64)
        pedido, rlock = self._localizar(pedido_id)
        with rlock:                                              # L2: atalho idempotente
            if pedido.entregue_em is not None:
                if pedido.codigo_confirmacao == codigo:
                    return self._view_pedido(pedido, self.relogio.agora())
                raise Conflito("pedido já foi confirmado com outro código",
                               {"codigo_confirmacao": pedido.codigo_confirmacao})
        # A Frota decide (é a dona de quem carrega o quê) e libera a vaga. Chamada de rede: NUNCA
        # segurando lock. Ela é idempotente pelo código, então o cliente HTTP pode repetir.
        resp = self._frota.exigir("POST", f"/interno/pedidos/{pedido_id}/liberar",
                                  {"entregador_id": entregador, "codigo_confirmacao": codigo},
                                  idempotente=True)
        with rlock:
            if pedido.entregue_em is None:
                agora = self.relogio.agora()
                pedido.entregue_em = agora.isoformat(timespec="seconds")
                pedido.entregue_atrasado = agora > pedido.hora_limite_entrega
                pedido.codigo_confirmacao = codigo
                pedido.entregador_responsavel_id = entregador
                pedido.versao_atribuicao = max(pedido.versao_atribuicao, int(resp.get("versao_atribuicao", 0)))
                self._gravar_pedido(pedido)                       # gravado antes de responder
                registrou = True
            elif pedido.codigo_confirmacao == codigo:            # outra requisição igual chegou antes
                registrou = False
            else:
                raise Conflito("pedido já foi confirmado com outro código",
                               {"codigo_confirmacao": pedido.codigo_confirmacao})
            view = self._view_pedido(pedido, self.relogio.agora())
        if registrou:
            self.metricas.inc("pedidos_entregues_atrasados" if pedido.entregue_atrasado else "pedidos_entregues")
            log.info("entrega de %s confirmada por %s (atrasada: %s)", pedido_id, entregador,
                     pedido.entregue_atrasado)
        return view

    def redespachar_pedido(self, pedido_id: str, dados: dict) -> dict:
        raise Conflito("o redespacho é feito pelo serviço de Frota")

    # ------------------------------------------------------------------ consultas
    def _view_pedido(self, p: Pedido, agora) -> dict:
        v = super()._view_pedido(p, agora)
        v["versao_atribuicao"] = p.versao_atribuicao
        return v

    def atribuicoes(self) -> dict:
        """Cópia local de 'quem leva cada pedido', para a auditoria comparar com a Frota."""
        with self._indice_lock:
            rests = [(r, self._lock_restaurante[r.restaurante_id]) for r in self._restaurantes.values()]
        out = {}
        for r, rlock in rests:
            with rlock:
                for pid in r.pedido_ids:
                    p = self._pedidos_get(pid)
                    out[pid] = {"entregador": p.entregador_responsavel_id, "versao": p.versao_atribuicao,
                                "entregue": p.entregue_em is not None}
        return {"pedidos": out}

    def estatisticas(self) -> dict:
        with self._notif_lock:
            por_status: dict[str, int] = {}
            for notif in self._notificacoes.values():
                por_status[notif.status] = por_status.get(notif.status, 0) + 1
            n_notif = len(self._notificacoes)
        with self._indice_lock:
            pedidos = list(self._pedidos.values())
            n_rest = len(self._restaurantes)
        abertos = [p for p in pedidos if p.entregue_em is None]
        contadores = self.metricas.snapshot()
        with self._fila_recalculo.all_tasks_done:
            recalculo = self._fila_recalculo.unfinished_tasks > 0
        return {"servico": "pedidos", "instancia": self.nome,
                "agora": self.relogio.agora().isoformat(timespec="seconds"),
                "transito_versao": self._transito.versao, "restaurantes": n_rest, "pedidos": len(pedidos),
                "notificacoes": n_notif, "pedidos_em_aberto": len(abertos),
                "pedidos_sem_entregador": sum(1 for p in abertos if p.entregador_responsavel_id is None),
                "notificacoes_por_status": por_status,
                "em_processamento": self._barramento.em_processamento(),
                "anuncios_pendentes": sum(1 for p in abertos if p.anunciado_limite != p.hora_limite_entrega),
                "recalculo_pendente": recalculo, "ocioso": self.ocioso(),
                "ultimo_recalculo": self.ultimo_recalculo, "recuperado_do_disco": self.recuperado,
                "persistencia": self._repo.caminho if self._repo is not None else None,
                "mensagens_processadas": contadores.get("mensagens_processadas", 0),
                "contadores": contadores, "threads_ativas": threading.active_count()}

    def auditoria(self) -> dict:
        """Invariantes LOCAIS do serviço de Pedidos (as que cruzam com a Frota ficam no gateway).
        Congela respeitando a hierarquia: L1 escrita -> todos os L2 em ordem -> L4."""
        violacoes: list[str] = []
        with self._transito_rw.escrita():
            ocioso = self.ocioso()
            transito = self._transito
            with self._indice_lock:
                rids = sorted(self._restaurantes)
            rlocks = [self._lock_restaurante[r] for r in rids]
            for lk in rlocks:
                lk.acquire()
            try:
                with self._indice_lock, self._notif_lock:
                    pedidos, notifs = dict(self._pedidos), dict(self._notificacoes)
                    if len(self._por_digital) != len(notifs):
                        violacoes.append("índice de impressões digitais diverge das notificações")
                    for dig, nid in self._por_digital.items():
                        if notifs[nid].impressao_digital != dig or nid != id_notificacao(dig):
                            violacoes.append(f"impressão digital inconsistente em {nid}")
                    por_notif: dict[str, int] = {}
                    for pe in pedidos.values():
                        por_notif[pe.notificacao_id] = por_notif.get(pe.notificacao_id, 0) + 1
                    if any(v > 1 for v in por_notif.values()):
                        violacoes.append("notificação com mais de um pedido")
                    processadas = {n.notificacao_id for n in notifs.values() if n.status == PROCESSADA}
                    if set(por_notif) != processadas:
                        violacoes.append("pedidos e notificações PROCESSADAS não batem 1:1")
                    for pid, pe in pedidos.items():
                        if pe.entregue_em is not None:
                            if (pe.entregue_em > _iso(pe.hora_limite_entrega)) != pe.entregue_atrasado:
                                violacoes.append(f"pedido {pid}: entregue_atrasado inconsistente")
                            if pe.entregador_responsavel_id is None:
                                violacoes.append(f"pedido {pid} entregue sem entregador")
                    if sum(len(self._restaurantes[r].pedido_ids) for r in rids) != len(pedidos):
                        violacoes.append("pedidos ligados aos restaurantes != total de pedidos")
                    if ocioso:
                        divergencias = 0
                        for pe in pedidos.values():
                            if pe.entregue_em is not None:
                                continue
                            ref = calcular_hora_limite(transito, pe.hora_notificacao, pe.tempo_preparo_min,
                                                       pe.distancia_km, pe.prioridade)
                            if ref.hora_limite != pe.hora_limite_entrega or pe.transito_versao != transito.versao:
                                divergencias += 1
                        if divergencias:
                            violacoes.append(f"{divergencias} pedidos divergem do recálculo sequencial")
                    abertos = [p for p in pedidos.values() if p.entregue_em is None]
            finally:
                for lk in reversed(rlocks):
                    lk.release()
        return {"ok": not violacoes, "violacoes": violacoes[:50], "total_violacoes": len(violacoes),
                "oraculo_executado": ocioso, "transito_versao": transito.versao, "notificacoes": len(notifs),
                "pedidos": len(pedidos), "pedidos_em_aberto": len(abertos),
                "pedidos_sem_entregador": sum(1 for p in abertos if p.entregador_responsavel_id is None)}


# =============================================================================== rotas HTTP
# Pedidos publica só a parte da API que é dele. As funções são as MESMAS da Entrega 1.
ROTAS: list = []


@rota("GET", "/health", tabela=ROTAS)
def _health(h, s):
    return 200, {"status": "ok", "servico": "pedidos", "instancia": s.nome}


for _metodo, _padrao, _fn in [
    ("GET", "/api/v1/restaurantes", http_api._restaurantes),
    ("POST", "/api/v1/restaurantes", http_api._novo_restaurante),
    ("GET", "/api/v1/restaurantes/" + P, http_api._restaurante),
    ("GET", "/api/v1/notificacoes/" + P, http_api._notificacao),
    ("GET", "/api/v1/pedidos", http_api._pedidos),
    ("GET", "/api/v1/pedidos/" + P, http_api._pedido),
    ("POST", "/api/v1/pedidos/" + P + "/entrega", http_api._confirmar_entrega),
    ("GET", "/api/v1/transito", http_api._transito),
    ("POST", "/api/v1/transito/janelas", http_api._janela),
    ("GET", "/api/v1/alertas", http_api._alertas),
    ("POST", "/api/v1/admin/relogio", http_api._relogio),
]:
    rota(_metodo, _padrao, tabela=ROTAS)(_fn)


@rota("POST", "/api/v1/admin/recalculo", tabela=ROTAS)
def _recalculo_forcado(h, s):
    return 202, s.agendar_recalculo_forcado(h.corpo_json())


@rota("GET", "/interno/metricas", tabela=ROTAS)
def _metricas(h, s):
    return 200, s.estatisticas()


@rota("GET", "/interno/auditoria", tabela=ROTAS)
def _auditoria(h, s):
    return 200, s.auditoria()


@rota("GET", "/interno/atribuicoes", tabela=ROTAS)
def _atribuicoes(h, s):
    return 200, s.atribuicoes()
