"""Gateway: a borda HTTP do sistema. SEM estado próprio, por isso roda em várias réplicas atrás
do balanceador (nginx) e qualquer uma atende qualquer requisição.

* `POST /api/v1/notificacoes` (o webhook das plataformas): valida, calcula a impressão digital,
  PUBLICA no broker e responde 202 na hora. Não espera o processamento e não fala com o serviço
  de Pedidos: se Pedidos estiver lento ou fora, as notificações esperam na fila durável.
  Broker fora -> 503 + Retry-After (a plataforma reenvia; a impressão digital torna o reenvio
  seguro). Nada é aceito sem estar gravado no broker (publisher confirm).
* O resto da API é encaminhado por HTTP ao serviço dono do dado (Pedidos ou Frota).
* `GET /api/v1/metricas` junta as métricas dos serviços e a profundidade das filas.
* `GET /api/v1/auditoria` roda a auditoria de cada serviço e, com o sistema parado (sem mensagem
  em trânsito), confere que a cópia de Pedidos e a Frota concordam sobre cada pedido.
"""
from __future__ import annotations

import hmac
import logging
import socket
import time
from concurrent.futures import ThreadPoolExecutor

from .. import http_api
from ..dominio import ErroValidacao, ServicoIndisponivel, Sobrecarga
from ..http_api import ErroHttp, P, rota
from ..nucleo import Metricas, _iso, impressao_digital, validar_notificacao
from .cliente import ClienteServico
from .mensagens import (FILA_FROTA, FILA_MORTAS, FILA_NOTIFICACOES, FILA_PEDIDOS_FROTA, NOTIFICACAO_RECEBIDA,
                        TODAS_AS_FILAS, BrokerIndisponivel, id_notificacao)

log = logging.getLogger("rota.gateway")


class Gateway:
    def __init__(self, barramento, url_pedidos: str, url_frota: str, nome: str = "gateway",
                 pares: dict[str, str] | None = None, token_interno: str | None = None,
                 token_admin: str | None = None) -> None:
        self.nome = nome
        self.metricas = Metricas()
        self._barramento = barramento
        barramento.metricas = self.metricas
        self.pedidos = ClienteServico("pedidos", url_pedidos, token=token_interno)
        self.frota = ClienteServico("frota", url_frota, token=token_interno)
        self.token_admin = token_admin
        # outras réplicas do gateway (só para o painel mostrar se estão de pé)
        self.pares = {n: ClienteServico(n, u) for n, u in (pares or {}).items() if n != nome}
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gateway-consulta")

    def parar(self) -> None:
        self._pool.shutdown(wait=False)
        self._barramento.fechar()

    # ------------------------------------------------------------------ ingestão (produtor)
    def receber_notificacao(self, dados: dict) -> dict:
        v = validar_notificacao(dados)
        digital = impressao_digital(v["plataforma"], v["numero_pedido"], v["hora_notificacao"], v["descricao"])
        nid = id_notificacao(digital)
        mensagem = {**v, "hora_notificacao": _iso(v["hora_notificacao"]), "impressao_digital": digital}
        t0 = time.perf_counter()
        try:
            self._barramento.publicar(NOTIFICACAO_RECEBIDA, mensagem, id_mensagem=digital)
            self.metricas.inc("publicacao_us", int((time.perf_counter() - t0) * 1e6))
        except BrokerIndisponivel:
            self.metricas.inc("notificacoes_recusadas_broker_fora")
            raise Sobrecarga("fila de mensagens indisponível; reenvie a notificação em instantes") from None
        self.metricas.inc("notificacoes_publicadas")
        log.debug("notificação %s (%s) publicada em %s", nid, v["numero_pedido"], NOTIFICACAO_RECEBIDA)
        return {"notificacao_id": nid, "impressao_digital": digital, "status": "PENDENTE",
                "restaurante_id": v["restaurante_id"], "numero_pedido": v["numero_pedido"],
                "plataforma": v["plataforma"], "hora_notificacao": mensagem["hora_notificacao"],
                "aceita_por": self.nome}

    # ------------------------------------------------------------------ consultas agregadas
    def _tentar(self, cliente: ClienteServico, caminho: str, timeout: float = 2.0):
        try:
            status, dados = cliente.chamar("GET", caminho, timeout=timeout)
        except ServicoIndisponivel:
            return None
        return dados if status == 200 else None

    @staticmethod
    def _porta_aberta(no: str) -> bool:
        host, porta = no.rsplit(":", 1)
        try:
            socket.create_connection((host, int(porta)), timeout=0.5).close()
            return True
        except OSError:
            return False

    def _profundidades(self) -> dict:
        return {f: self._barramento.profundidade(f) for f in TODAS_AS_FILAS}

    def metricas_agregadas(self) -> dict:
        f_ped = self._pool.submit(self._tentar, self.pedidos, "/interno/metricas")
        f_fro = self._pool.submit(self._tentar, self.frota, "/interno/metricas")
        f_pares = {n: self._pool.submit(self._tentar, c, "/health", 1.0) for n, c in self.pares.items()}
        nos = getattr(self._barramento, "nos", [])
        f_nos = {no: self._pool.submit(self._porta_aberta, no) for no in nos}
        filas = self._profundidades()
        mp, mf = f_ped.result(), f_fro.result()
        broker_ok = all(v is not None for v in filas.values())
        servicos = [{"nome": self.nome, "papel": "gateway (respondeu esta consulta)", "ok": True}]
        servicos += [{"nome": n, "papel": "gateway", "ok": f.result() is not None} for n, f in sorted(f_pares.items())]
        servicos += [{"nome": "pedidos", "papel": "pedidos, trânsito e alertas", "ok": mp is not None},
                     {"nome": "frota", "papel": "entregadores e despacho", "ok": mf is not None},
                     ]
        if len(f_nos) > 1:                    # cluster: um item por nó do broker
            servicos += [{"nome": no.split(":")[0], "papel": "nó do broker (filas replicadas)",
                          "ok": f.result()} for no, f in f_nos.items()]
        else:
            servicos.append({"nome": "rabbitmq", "papel": "broker de mensagens", "ok": broker_ok})
        mp, mf = mp or {}, mf or {}

        def soma(*nomes):
            valores = [filas.get(n) for n in nomes]
            return None if any(v is None for v in valores) else sum(valores)

        ocioso = bool(mp.get("ocioso")) and bool(mf.get("ocioso")) and soma(*TODAS_AS_FILAS[:-1]) == 0
        return {"agora": mp.get("agora"), "transito_versao": mp.get("transito_versao"),
                "restaurantes": mp.get("restaurantes"), "pedidos": mp.get("pedidos"),
                "pedidos_aguardando_entregador": mf.get("pedidos_aguardando_entregador"),
                "fila_ingestao": filas.get(FILA_NOTIFICACOES),
                "fila_despacho": soma(FILA_FROTA, FILA_PEDIDOS_FROTA),
                "mensagens_mortas": filas.get(FILA_MORTAS),
                "recalculo_pendente": not (mp.get("ocioso") and mf.get("ocioso")),
                "ocioso": ocioso, "filas": filas, "servicos": servicos,
                "gateway": {"instancia": self.nome, "contadores": self.metricas.snapshot()},
                "detalhes": {"pedidos": mp or None, "frota": mf or None}}

    # ------------------------------------------------------------------ auditoria distribuída
    def _foto_quiescencia(self):
        """(parado?, assinatura). Parado = nenhuma mensagem pronta nas filas, nenhum serviço
        processando nada. A assinatura muda se qualquer mensagem foi processada entre duas fotos."""
        mp = self._tentar(self.pedidos, "/interno/metricas")
        mf = self._tentar(self.frota, "/interno/metricas")
        filas = self._profundidades()
        if mp is None or mf is None or any(v is None for v in filas.values()):
            return False, None
        parado = mp["ocioso"] and mf["ocioso"] and all(filas[f] == 0 for f in TODAS_AS_FILAS[:-1])
        return parado, (mp["mensagens_processadas"], mf["mensagens_processadas"], tuple(sorted(filas.items())))

    def _aguardar_quiescencia(self, espera_max: float):
        """Duas fotos seguidas, com 300 ms entre elas, iguais e paradas. Uma mensagem que estava no
        buffer de um consumidor (entregue mas ainda não tratada) muda a assinatura nesse intervalo."""
        limite = time.monotonic() + espera_max
        while True:
            parado, a1 = self._foto_quiescencia()
            if parado:
                time.sleep(0.3)
                parado2, a2 = self._foto_quiescencia()
                if parado2 and a1 == a2:
                    return a2
            if time.monotonic() >= limite:
                return None
            time.sleep(0.2)

    def auditoria(self, espera_max: float = 10.0) -> dict:
        assinatura = self._aguardar_quiescencia(espera_max)
        ap = self.pedidos.exigir("GET", "/interno/auditoria")
        af = self.frota.exigir("GET", "/interno/auditoria")
        violacoes = [f"pedidos: {v}" for v in ap["violacoes"]] + [f"frota: {v}" for v in af["violacoes"]]
        cruzada = False
        if assinatura is not None:
            ep = self.pedidos.exigir("GET", "/interno/atribuicoes")["pedidos"]
            ef = self.frota.exigir("GET", "/interno/atribuicoes")["pedidos"]
            parado, depois = self._foto_quiescencia()
            if parado and depois == assinatura:              # nada se mexeu durante a coleta
                cruzada = True
                violacoes += self._comparar(ep, ef)
        return {"ok": not violacoes, "violacoes": violacoes[:50], "total_violacoes": len(violacoes),
                "verificacao_cruzada": cruzada,
                "oraculo_executado": bool(ap.get("oraculo_executado")) and cruzada,
                "transito_versao": ap.get("transito_versao"), "notificacoes": ap.get("notificacoes"),
                "pedidos": ap.get("pedidos"), "pedidos_em_aberto": ap.get("pedidos_em_aberto"),
                "pedidos_aguardando_entregador": af.get("pedidos_aguardando_entregador"),
                "servicos": {"pedidos": ap, "frota": af}}

    @staticmethod
    def _comparar(ep: dict, ef: dict) -> list[str]:
        v = []
        for pid in sorted(set(ep) | set(ef)):
            p, f = ep.get(pid), ef.get(pid)
            if p is None:
                v.append(f"frota conhece {pid}, que o serviço de pedidos não tem")
            elif f is None:
                v.append(f"pedido {pid} nunca chegou à frota")
            else:
                if p["entregue"] != f["finalizado"]:
                    v.append(f"pedido {pid}: entregue em pedidos={p['entregue']}, na frota={f['finalizado']}")
                if p["entregador"] != f["entregador"] or p["versao"] != f["versao"]:
                    v.append(f"pedido {pid}: responsável diverge (pedidos={p['entregador']} v{p['versao']}, "
                             f"frota={f['entregador']} v{f['versao']})")
        return v


# =============================================================================== rotas HTTP
ROTAS: list = []


@rota("GET", "/health", tabela=ROTAS)
def _health(h, g):
    return 200, {"status": "ok", "servico": "gateway", "instancia": g.nome}


rota("GET", "/", tabela=ROTAS)(http_api._raiz)
rota("GET", "/static/" + P, tabela=ROTAS)(http_api._estatico)


@rota("POST", "/api/v1/notificacoes", tabela=ROTAS)
def _nova_notificacao(h, g):
    return 202, g.receber_notificacao(h.corpo_json())        # 202: aceita, processamento assíncrono


def _encaminhar(destino: str):
    """Repassa método, caminho (com a query) e corpo ao serviço dono; devolve a resposta dele."""
    def fn(h, g, *_):
        corpo = h.corpo_json() if h.command == "POST" else None
        return getattr(g, destino).chamar(h.command, h.path, corpo)
    return fn


for _metodo, _padrao, _destino in [
    ("GET", "/api/v1/entregadores", "frota"),
    ("POST", "/api/v1/entregadores", "frota"),
    ("GET", "/api/v1/restaurantes", "pedidos"),
    ("POST", "/api/v1/restaurantes", "pedidos"),
    ("GET", "/api/v1/restaurantes/" + P, "pedidos"),
    ("GET", "/api/v1/pedidos", "pedidos"),
    ("GET", "/api/v1/pedidos/" + P, "pedidos"),
    ("POST", "/api/v1/pedidos/" + P + "/entrega", "pedidos"),
    ("GET", "/api/v1/transito", "pedidos"),
    ("POST", "/api/v1/transito/janelas", "pedidos"),
    ("GET", "/api/v1/alertas", "pedidos"),
]:
    rota(_metodo, _padrao, tabela=ROTAS)(_encaminhar(_destino))


@rota("POST", "/api/v1/admin/recalculo", tabela=ROTAS)
@rota("POST", "/api/v1/admin/relogio", tabela=ROTAS)
def _admin_relogio(h, g):
    """Rotas de administração exigem o token de admin (Authorization: Bearer <token>) quando ele
    está configurado (ROTA_TOKEN_ADMIN). Avançar o relógio mexe em todos os prazos."""
    if g.token_admin:
        enviado = (h.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(enviado.encode(), g.token_admin.encode()):
            h._descartar_corpo_pendente()
            raise ErroHttp(401, "NAO_AUTORIZADO", "envie o token de administrador: Authorization: Bearer <token>")
    return _encaminhar("pedidos")(h, g)


@rota("GET", "/api/v1/notificacoes/" + P, tabela=ROTAS)
def _notificacao(h, g, nid):
    status, dados = g.pedidos.chamar("GET", h.path)
    if status == 404 and isinstance(dados, dict) and "erro" in dados:
        dados["erro"]["mensagem"] += (" (se ela acabou de ser enviada, ainda pode estar na fila; "
                                      "consulte de novo em instantes)")
    return status, dados


@rota("POST", "/api/v1/pedidos/" + P + "/redespacho", tabela=ROTAS)
def _redespacho(h, g, pid):
    """A Frota decide e responde. A cópia em Pedidos é atualizada pelo evento (assíncrono); para
    o cliente não ler o valor antigo logo após a própria escrita, a resposta usa o que a Frota
    acabou de decidir se a cópia ainda estiver numa versão anterior."""
    status, r = g.frota.chamar("POST", h.path, h.corpo_json())
    if status != 200:
        return status, r
    try:
        s2, pedido = g.pedidos.chamar("GET", f"/api/v1/pedidos/{pid}")
    except ServicoIndisponivel:
        return 200, r
    if s2 != 200:
        return 200, r
    if pedido.get("versao_atribuicao", 0) < r["versao_atribuicao"]:
        pedido["entregador_responsavel_id"] = r["entregador_responsavel_id"]
        pedido["versao_atribuicao"] = r["versao_atribuicao"]
    pedido["decisao_frota"] = r          # o que ESTE comando decidiu (o pedido pode já ter mudado depois)
    return 200, pedido


@rota("GET", "/api/v1/metricas", tabela=ROTAS)
def _metricas(h, g):
    return 200, g.metricas_agregadas()


@rota("GET", "/api/v1/auditoria", tabela=ROTAS)
def _auditoria(h, g):
    espera = h.query.get("espera", "10")
    try:
        espera_s = float(espera)
    except ValueError:
        raise ErroValidacao("parâmetro 'espera' deve ser número de segundos") from None
    if not 0 <= espera_s <= 60:
        raise ErroValidacao("parâmetro 'espera' deve estar entre 0 e 60")
    return 200, g.auditoria(espera_s)
