"""Serviço de Frota: dono dos entregadores, das agendas (capacidade) e da fila de espera.

Por que é um serviço separado: a capacidade de um entregador é um recurso GLOBAL (ele leva
pedidos de qualquer restaurante), enquanto os pedidos se dividem naturalmente por restaurante.
Com um único dono para a capacidade, a regra "nunca acima da capacidade" continua sendo uma
seção crítica local — não precisa de lock distribuído — e o serviço de Pedidos pode, no futuro,
ser particionado por restaurante sem que duas partições disputem o mesmo entregador.

Entradas:
  * fila `frota.pedidos` (eventos `pedido.criado` / `pedido.recalculado`, vindos de Pedidos):
    pedido novo -> tenta atribuir ao entregador de menor carga com vaga; sem vaga -> fila de espera
    ordenada pela hora limite. Recalculado -> atualiza a hora limite (reordena a espera);
  * HTTP `POST /interno/pedidos/{id}/liberar` (Pedidos, ao confirmar uma entrega);
  * HTTP `POST /api/v1/pedidos/{id}/redespacho` (gateway).
Saídas (fila `pedidos.frota`): `pedido.atribuido` (com versão) e `pedido.aguardando`.

Persistência (entrega final): cada mudança de estado é gravada em SQLite DENTRO do lock, antes
do ack da mensagem e antes da resposta HTTP; na subida, o estado (agendas e fila de espera
inclusive) é reconstruído do disco. Matar a frota no meio da operação não perde atribuições.

Concorrência: um único lock protege todo o estado. Aqui toda decisão é em memória e leva
microssegundos, e nada de rede acontece segurando o lock (publicar é sempre depois de soltá-lo).
O paralelismo entre restaurantes, que motivou os locks finos da Entrega 1, mora no serviço de
Pedidos.
"""
from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass
from datetime import datetime

from .. import http_api
from ..dominio import Conflito, Entregador, ErroValidacao, NaoEncontrado, id_valido
from ..http_api import P, rota
from ..nucleo import _PILULA, _SINAL_DESPACHO, Metricas, _numero, _texto
from .mensagens import (FILA_FROTA, PEDIDO_AGUARDANDO, PEDIDO_ATRIBUIDO, BrokerIndisponivel,
                        ErroPermanente, Mensagem)
from .persistencia import Repositorio, de_dict, para_dict

log = logging.getLogger("rota.frota")


@dataclass
class PedidoFrota:
    """O que a Frota precisa saber de um pedido (a cópia dela; o pedido completo mora em Pedidos)."""
    pedido_id: str
    restaurante_id: str
    numero_pedido: str
    hora_limite: datetime
    versao_sla: int                        # transito_versao do cálculo: descarta recálculo velho
    entregador: str | None = None
    versao: int = 0                        # versão da atribuição: sobe a cada troca de dono
    versao_anunciada: int = 0              # última versão publicada em pedido.atribuido
    motivo: str | None = None              # criacao | espera | redespacho
    de: str | None = None
    finalizado_por: str | None = None      # entregador que confirmou a entrega
    codigo: str | None = None
    revisao: int = 0                       # sobe a cada gravação no disco


class ServicoFrota:
    def __init__(self, barramento, nome: str = "frota", consumidores: int = 2, prefetch: int = 10,
                 intervalo_varredura: float = 1.0, repositorio: Repositorio | None = None) -> None:
        self.nome = nome
        self.metricas = Metricas()
        self._barramento = barramento
        barramento.metricas = self.metricas
        self._consumidores, self._prefetch = consumidores, prefetch
        self._intervalo = intervalo_varredura
        self._lock = threading.Lock()
        self._entregadores: dict[str, Entregador] = {}     # ordem de cadastro = desempate
        self._agenda: dict[str, set] = {}
        self._pedidos: dict[str, PedidoFrota] = {}
        self._aguardando: set[str] = set()
        self._sinal: queue.Queue = queue.Queue()
        self._parar = threading.Event()
        self._threads: list[threading.Thread] = []
        self._repo = repositorio
        self.recuperado = {"entregadores": 0, "pedidos": 0}
        if repositorio is not None:
            self._carregar_estado()

    # ------------------------------------------------------------------ persistência
    def _carregar_estado(self) -> None:
        for d in self._repo.carregar("entregador"):
            e = Entregador(d["entregador_id"], d["nome"], d["veiculo"], d["capacidade"])
            self._entregadores[e.entregador_id] = e
            self._agenda[e.entregador_id] = set()
        for d in self._repo.carregar("pedido_frota"):
            p = de_dict(PedidoFrota, d, ("hora_limite",))
            p.versao_anunciada = 0            # na dúvida, republica: Pedidos descarta versão repetida
            self._pedidos[p.pedido_id] = p
            if p.finalizado_por is None:
                if p.entregador is None:
                    self._aguardando.add(p.pedido_id)
                else:
                    self._agenda[p.entregador].add(p.pedido_id)
        self.recuperado = {"entregadores": len(self._entregadores), "pedidos": len(self._pedidos)}
        if self._pedidos:
            log.warning("estado recuperado do disco (%s): %d pedidos, %d em agendas, %d na fila de espera",
                        self._repo.caminho, len(self._pedidos), sum(len(a) for a in self._agenda.values()),
                        len(self._aguardando))

    def _salvar(self, p: PedidoFrota) -> None:
        """Chamada com o lock em mãos (o repositório é folha)."""
        if self._repo is not None:
            p.revisao += 1
            self._repo.salvar("pedido_frota", p.pedido_id, para_dict(p, ("hora_limite",)), p.revisao)

    # ------------------------------------------------------------------ ciclo de vida
    def iniciar(self) -> None:
        self._threads = [threading.Thread(target=self._worker_despacho, name="despacho", daemon=True),
                         threading.Thread(target=self._loop_varredura, name="varredura", daemon=True)]
        for t in self._threads:
            t.start()
        self.iniciar_consumo()
        log.info("serviço de frota iniciado")

    def iniciar_consumo(self) -> None:
        self._barramento.consumir(FILA_FROTA, self.ao_evento_pedido, consumidores=self._consumidores,
                                  prefetch=self._prefetch)

    def parar_consumo(self) -> None:
        self._barramento.parar_consumo()

    def parar(self, timeout: float = 10.0) -> None:
        self._barramento.parar_consumo(timeout)
        self._parar.set()
        self._sinal.put(_PILULA)
        for t in self._threads:
            t.join(timeout)
        self._threads.clear()
        self._barramento.fechar()
        if self._repo is not None:
            self._repo.fechar()
        log.info("serviço de frota parado")

    def ocioso(self) -> bool:
        if self._barramento.em_processamento():
            return False
        with self._sinal.all_tasks_done:
            if self._sinal.unfinished_tasks:
                return False
        with self._lock:
            return not self._pendentes_de_anuncio()

    # ------------------------------------------------------------------ cadastro
    def cadastrar_entregador(self, dados: dict) -> dict:
        eid = _texto(dados, "entregador_id", maximo=64)
        if not id_valido(eid):
            raise ErroValidacao("entregador_id aceita letras, números, '.', '_' e '-'")
        capacidade = _numero(dados, "capacidade", 1, 10)
        if capacidade != int(capacidade):
            raise ErroValidacao("capacidade deve ser um inteiro")
        ent = Entregador(eid, _texto(dados, "nome"), _texto(dados, "veiculo", maximo=20), int(capacidade))
        with self._lock:
            if eid in self._entregadores:
                raise Conflito("entregador já cadastrado", {"entregador_id": eid})
            self._entregadores[eid] = ent
            self._agenda[eid] = set()
            if self._repo is not None:
                self._repo.salvar("entregador", eid, para_dict(ent))
        self._sinal.put_nowait(_SINAL_DESPACHO)      # vaga nova: pode haver pedido esperando
        return self._view_entregador(ent, 0)

    @staticmethod
    def _view_entregador(e: Entregador, abertos: int) -> dict:
        return {"entregador_id": e.entregador_id, "nome": e.nome, "veiculo": e.veiculo,
                "capacidade": e.capacidade, "pedidos_em_aberto": abertos}

    def listar_entregadores(self) -> list:
        with self._lock:
            return [self._view_entregador(e, len(self._agenda[e.entregador_id]))
                    for e in self._entregadores.values()]

    # ------------------------------------------------------------------ consumidor: pedidos novos/recalculados
    def ao_evento_pedido(self, msg: Mensagem) -> None:
        d = msg.dados
        try:
            pid = d["pedido_id"]
            limite = datetime.fromisoformat(d["hora_limite_entrega"])
            versao_sla = d["transito_versao"]
            if not isinstance(pid, str) or not id_valido(pid) or isinstance(versao_sla, bool) \
                    or not isinstance(versao_sla, int):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ErroPermanente(f"evento {msg.tipo} malformado") from None
        with self._lock:
            p = self._pedidos.get(pid)
            if p is not None:                                   # já conhecido: upsert da hora limite
                if versao_sla > p.versao_sla:
                    p.hora_limite, p.versao_sla = limite, versao_sla
                    self._salvar(p)
                    self.metricas.inc("limites_atualizados")
                else:
                    self.metricas.inc("eventos_repetidos_ou_obsoletos")
                return
            p = PedidoFrota(pid, str(d.get("restaurante_id")), str(d.get("numero_pedido")), limite, versao_sla)
            self._pedidos[pid] = p
            atribuido = self._tentar_atribuir(p, "criacao") is not None
            if not atribuido:
                self._aguardando.add(pid)
            self._salvar(p)                                     # antes do ack
        self.metricas.inc("pedidos_recebidos")
        log.debug("pedido %s %s", pid, f"atribuído a {p.entregador}" if atribuido else "na fila de espera")
        if atribuido:
            self._anunciar(pid)
        else:
            self.metricas.inc("pedidos_em_espera")
            try:                                                 # informativo (vira alerta): melhor esforço
                self._barramento.publicar(PEDIDO_AGUARDANDO, {"pedido_id": pid, "restaurante_id": p.restaurante_id},
                                          id_mensagem=f"{pid}:aguardando")
            except BrokerIndisponivel:
                self.metricas.inc("anuncios_adiados")

    # ------------------------------------------------------------------ decisão de despacho (com o lock em mãos)
    def _tentar_atribuir(self, p: PedidoFrota, motivo: str) -> str | None:
        """Entregador de menor carga com vaga; empate -> ordem de cadastro."""
        melhor = None
        for e in self._entregadores.values():
            carga = len(self._agenda[e.entregador_id])
            if carga < e.capacidade and (melhor is None or carga < len(self._agenda[melhor.entregador_id])):
                melhor = e
        if melhor is None:
            return None
        self._agenda[melhor.entregador_id].add(p.pedido_id)
        p.de, p.entregador, p.motivo = p.entregador, melhor.entregador_id, motivo
        p.versao += 1
        return melhor.entregador_id

    def _despachar_espera(self) -> list[str]:
        """Enquanto houver vaga, ela vai para o pedido em espera de MENOR hora limite."""
        atribuidos = []
        while self._aguardando:
            pid = min(self._aguardando, key=lambda i: (self._pedidos[i].hora_limite, i))
            if self._tentar_atribuir(self._pedidos[pid], "espera") is None:
                break
            self._aguardando.discard(pid)
            self._salvar(self._pedidos[pid])
            atribuidos.append(pid)
        return atribuidos

    def _worker_despacho(self) -> None:
        while True:
            item = self._sinal.get()
            try:
                if item is _PILULA:
                    return
                with self._lock:
                    atribuidos = self._despachar_espera()
                if atribuidos:
                    self.metricas.inc("pedidos_despachados_apos_espera", len(atribuidos))
                for pid in atribuidos:
                    self._anunciar(pid)
            except Exception:
                log.exception("falha no despacho")
            finally:
                self._sinal.task_done()

    def _ha_vaga(self) -> bool:
        return any(len(self._agenda[e.entregador_id]) < e.capacidade for e in self._entregadores.values())

    # ------------------------------------------------------------------ anúncio (caixa de saída)
    def _anunciar(self, pid: str) -> bool:
        with self._lock:
            p = self._pedidos[pid]
            if p.entregador is None or p.versao_anunciada >= p.versao:
                return True
            versao = p.versao
            dados = {"pedido_id": pid, "entregador_id": p.entregador, "versao": versao, "motivo": p.motivo,
                     "de": p.de}
        try:
            self._barramento.publicar(PEDIDO_ATRIBUIDO, dados, id_mensagem=f"{pid}:atribuicao:{versao}")
        except BrokerIndisponivel as e:
            log.warning("não anunciei a atribuição de %s (%s); a varredura tenta de novo", pid, e)
            self.metricas.inc("anuncios_adiados")
            return False
        with self._lock:
            p.versao_anunciada = max(p.versao_anunciada, versao)
        return True

    def _pendentes_de_anuncio(self) -> list[str]:
        """Chamada com o lock em mãos."""
        return [pid for pid, p in self._pedidos.items()
                if p.entregador is not None and p.finalizado_por is None and p.versao_anunciada < p.versao]

    def _loop_varredura(self) -> None:
        """Rede de segurança periódica: republica atribuições que não saíram (broker fora) e
        acorda o despacho se há vaga e pedido esperando."""
        while not self._parar.wait(self._intervalo):
            try:
                self.varrer()
            except Exception:
                log.exception("falha na varredura")

    def varrer(self) -> None:
        with self._lock:
            pendentes = self._pendentes_de_anuncio()
            acordar = bool(self._aguardando) and self._ha_vaga()
        for pid in pendentes:
            if not self._anunciar(pid):
                break
        if acordar:
            self._sinal.put_nowait(_SINAL_DESPACHO)

    # ------------------------------------------------------------------ comandos (HTTP)
    def liberar(self, pedido_id: str, dados: dict) -> dict:
        """Confirmação de entrega: só o responsável ATUAL pode. Idempotente pelo código."""
        entregador = _texto(dados, "entregador_id", maximo=64)
        codigo = _texto(dados, "codigo_confirmacao", maximo=64)
        liberou = False
        with self._lock:
            p = self._pedidos.get(pedido_id)
            if p is None:
                raise Conflito("o pedido ainda não tem entregador atribuído", {"pedido_id": pedido_id})
            if p.finalizado_por is not None:
                if p.codigo != codigo:
                    raise Conflito("pedido já foi confirmado com outro código", {"codigo_confirmacao": p.codigo})
            else:
                if p.entregador != entregador:
                    raise Conflito("somente o entregador responsável pode confirmar a entrega",
                                   {"entregador_responsavel_id": p.entregador})
                self._agenda[entregador].discard(pedido_id)
                p.finalizado_por, p.codigo = entregador, codigo
                self._salvar(p)                                 # antes de responder
                liberou = True
            resposta = {"pedido_id": pedido_id, "entregador_id": p.finalizado_por,
                        "versao_atribuicao": p.versao}
            ha_espera = bool(self._aguardando)
        if liberou:
            self.metricas.inc("entregas_confirmadas")
            log.info("vaga de %s liberada: entrega de %s confirmada", entregador, pedido_id)
            if ha_espera:
                self._sinal.put_nowait(_SINAL_DESPACHO)
        return resposta

    def redespachar_pedido(self, pedido_id: str, dados: dict) -> dict:
        destino = _texto(dados, "entregador_destino", maximo=64)
        mudou = False
        with self._lock:
            dest = self._entregadores.get(destino)
            if dest is None:
                raise ErroValidacao("entregador_destino não cadastrado", {"entregador_id": destino})
            p = self._pedidos.get(pedido_id)
            if p is None:
                raise NaoEncontrado("pedido não encontrado na frota (pode ainda estar a caminho pela fila)",
                                    {"pedido_id": pedido_id})
            if p.finalizado_por is not None:
                raise Conflito("pedido já entregue não pode ser redespachado")
            origem = p.entregador
            if origem != destino:
                if len(self._agenda[destino]) >= dest.capacidade:
                    raise Conflito("entregador destino está no limite de capacidade",
                                   {"capacidade": dest.capacidade})
                if origem is None:
                    self._aguardando.discard(pedido_id)
                else:
                    self._agenda[origem].discard(pedido_id)
                self._agenda[destino].add(pedido_id)
                p.de, p.entregador, p.motivo = origem, destino, "redespacho"
                p.versao += 1
                self._salvar(p)                                 # antes de responder
                mudou = True
            resposta = {"pedido_id": pedido_id, "entregador_responsavel_id": destino, "de": origem,
                        "versao_atribuicao": p.versao, "mudou": mudou}
        if mudou:
            self.metricas.inc("pedidos_redespachados")
            log.info("pedido %s redespachado: %s -> %s (v%d)", pedido_id, origem, destino, resposta["versao_atribuicao"])
            self._anunciar(pedido_id)
            if origem is not None:
                self._sinal.put_nowait(_SINAL_DESPACHO)          # a origem ganhou uma vaga
        return resposta

    # ------------------------------------------------------------------ consultas
    def atribuicoes(self) -> dict:
        with self._lock:
            return {"pedidos": {pid: {"entregador": p.entregador, "versao": p.versao,
                                      "finalizado": p.finalizado_por is not None}
                                for pid, p in self._pedidos.items()}}

    def estatisticas(self) -> dict:
        ocioso = self.ocioso()
        with self._lock:
            em_aberto = sum(1 for p in self._pedidos.values() if p.finalizado_por is None)
            ocupacao = sum(len(a) for a in self._agenda.values())
            capacidade = sum(e.capacidade for e in self._entregadores.values())
            pendentes = len(self._pendentes_de_anuncio())
            dados = {"servico": "frota", "instancia": self.nome, "entregadores": len(self._entregadores),
                     "capacidade_total": capacidade, "ocupacao": ocupacao,
                     "pedidos_conhecidos": len(self._pedidos), "pedidos_em_aberto": em_aberto,
                     "pedidos_aguardando_entregador": len(self._aguardando),
                     "pedidos_finalizados": len(self._pedidos) - em_aberto, "anuncios_pendentes": pendentes}
        contadores = self.metricas.snapshot()
        dados.update({"em_processamento": self._barramento.em_processamento(), "ocioso": ocioso,
                      "recuperado_do_disco": self.recuperado,
                      "persistencia": self._repo.caminho if self._repo is not None else None,
                      "despacho_pendente": self._sinal.qsize() > 0,
                      "mensagens_processadas": contadores.get("mensagens_processadas", 0),
                      "contadores": contadores, "threads_ativas": threading.active_count()})
        return dados

    def auditoria(self) -> dict:
        ocioso = self.ocioso()                 # antes do lock: ocioso() também o adquire
        violacoes: list[str] = []
        with self._lock:
            dono: dict[str, list] = {}
            for eid, agenda in self._agenda.items():
                if len(agenda) > self._entregadores[eid].capacidade:
                    violacoes.append(f"entregador {eid} excede a capacidade "
                                     f"({len(agenda)}/{self._entregadores[eid].capacidade})")
                for pid in agenda:
                    dono.setdefault(pid, []).append(eid)
            for pid in dono:
                if pid not in self._pedidos:
                    violacoes.append(f"agenda contém pedido desconhecido {pid}")
            for pid, p in self._pedidos.items():
                donos = dono.get(pid, [])
                if p.finalizado_por is not None:
                    if donos:
                        violacoes.append(f"pedido entregue {pid} ainda em agenda {donos}")
                elif p.entregador is not None:
                    if donos != [p.entregador]:
                        violacoes.append(f"pedido {pid} em agendas {donos}, responsável {p.entregador}")
                    if pid in self._aguardando:
                        violacoes.append(f"pedido {pid} na fila de espera mas já tem entregador")
                else:
                    if donos:
                        violacoes.append(f"pedido {pid} sem entregador mas está em agenda {donos}")
                    if pid not in self._aguardando:
                        violacoes.append(f"pedido {pid} sem entregador não está na fila de espera")
            for pid in self._aguardando:
                if pid not in self._pedidos:
                    violacoes.append(f"fila de espera contém pedido desconhecido {pid}")
            if ocioso and self._aguardando and self._ha_vaga():
                violacoes.append("há vaga livre e pedido esperando com o serviço ocioso")
            resumo = {"pedidos_conhecidos": len(self._pedidos), "pedidos_aguardando_entregador": len(self._aguardando),
                      "ocupacao": sum(len(a) for a in self._agenda.values())}
        return {"ok": not violacoes, "violacoes": violacoes[:50], "total_violacoes": len(violacoes),
                "ocioso": ocioso, **resumo}


# =============================================================================== rotas HTTP
ROTAS: list = []


@rota("GET", "/health", tabela=ROTAS)
def _health(h, s):
    return 200, {"status": "ok", "servico": "frota", "instancia": s.nome}


for _metodo, _padrao, _fn in [
    ("GET", "/api/v1/entregadores", http_api._entregadores),
    ("POST", "/api/v1/entregadores", http_api._novo_entregador),
    ("POST", "/api/v1/pedidos/" + P + "/redespacho", http_api._redespachar),
]:
    rota(_metodo, _padrao, tabela=ROTAS)(_fn)


@rota("POST", "/interno/pedidos/" + P + "/liberar", tabela=ROTAS)
def _liberar(h, s, pid):
    return 200, s.liberar(pid, h.corpo_json())


@rota("GET", "/interno/metricas", tabela=ROTAS)
def _metricas(h, s):
    return 200, s.estatisticas()


@rota("GET", "/interno/auditoria", tabela=ROTAS)
def _auditoria(h, s):
    return 200, s.auditoria()


@rota("GET", "/interno/atribuicoes", tabela=ROTAS)
def _atribuicoes(h, s):
    return 200, s.atribuicoes()
