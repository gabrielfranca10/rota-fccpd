"""Modo distribuído, em processo: gateway, pedidos e frota com servidores HTTP de verdade (portas
efêmeras) e o broker em memória (mesma semântica de ack/devolução/fila de mortas do RabbitMQ).
Não precisa de Docker; o teste com RabbitMQ real é o job "distribuido" do CI (docker compose)."""
import http.client
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime

from rota.distribuido import frota as mod_frota
from rota.distribuido import gateway as mod_gateway
from rota.distribuido import pedidos as mod_pedidos
from rota.distribuido.barramento import BarramentoMemoria, BrokerMemoria
from rota.distribuido.persistencia import Repositorio
from rota.distribuido.mensagens import (FILA_FROTA, FILA_MORTAS, FILA_NOTIFICACOES, LIMITE_ENTREGAS,
                                        NOTIFICACAO_RECEBIDA, PEDIDO_ATRIBUIDO, Mensagem)
from rota.http_api import ServidorComPool
from rota.relogio import BRT
from rota.seed import popular_entregadores, popular_restaurantes
from tests.apoio import notif


def ate(condicao, timeout=5.0, passo=0.01):
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        valor = condicao()
        if valor:
            return valor
        time.sleep(passo)
    return condicao()


class Cluster:
    """Os três serviços no mesmo processo, cada um com o seu servidor HTTP e o seu cliente do broker.

    `pasta`: grava o estado de pedidos e frota em SQLite (como nos containers) e permite
    `reiniciar("pedidos")`/`reiniciar("frota")`: o serviço antigo para, um NOVO objeto sobe lendo
    o mesmo disco e assume o mesmo servidor HTTP (mesma porta, como o container reiniciado)."""

    def __init__(self, restaurantes=10, pasta=None, token=None, token_admin=None, processos=0):
        self.broker = BrokerMemoria()
        self.pasta, self.token, self.processos = pasta, token, processos
        self.servidores = {}
        self.frota = self._nova_frota()
        url_frota = self._servir(self.frota, mod_frota.ROTAS, "frota", token)
        self.url_frota = url_frota
        self.pedidos = self._novo_pedidos()
        popular_restaurantes(self.pedidos, restaurantes)
        url_pedidos = self._servir(self.pedidos, mod_pedidos.ROTAS, "pedidos", token)
        self.gateway = mod_gateway.Gateway(BarramentoMemoria(self.broker, "gateway"), url_pedidos, url_frota,
                                           nome="gateway-teste", token_interno=token, token_admin=token_admin)
        self.porta = int(self._servir(self.gateway, mod_gateway.ROTAS, "gateway-teste", None).rsplit(":", 1)[1])
        self.frota.iniciar()
        self.pedidos.iniciar()

    def _repo(self, nome):
        return Repositorio(os.path.join(self.pasta, f"{nome}.db")) if self.pasta else None

    def _nova_frota(self):
        f = mod_frota.ServicoFrota(BarramentoMemoria(self.broker, "frota"), intervalo_varredura=0.05,
                                   repositorio=self._repo("frota"))
        if not f.listar_entregadores():
            popular_entregadores(f)
        return f

    def _novo_pedidos(self):
        rel = mod_pedidos.RelogioSimuladoPersistente(datetime(2026, 9, 21, 11, 0, tzinfo=BRT))
        return mod_pedidos.ServicoPedidos(BarramentoMemoria(self.broker, "pedidos"), self.url_frota, rel,
                                          intervalo_monitor=0.05, repositorio=self._repo("pedidos"),
                                          processos_recalculo=self.processos, token_interno=self.token)

    def reiniciar(self, nome):
        antigo = getattr(self, nome)
        antigo.parar()
        novo = self._nova_frota() if nome == "frota" else self._novo_pedidos()
        self.servidores[nome].nucleo = novo
        setattr(self, nome, novo)
        novo.iniciar()
        return novo

    def _servir(self, servico, rotas, nome, token):
        srv = ServidorComPool(("127.0.0.1", 0), servico, workers=16, rotas=rotas, nome_servico=nome, token=token)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.servidores[nome] = srv
        return f"http://127.0.0.1:{srv.server_port}"

    def parar(self):
        for srv in self.servidores.values():
            srv.shutdown()
            srv.server_close()
        self.pedidos.parar()
        self.frota.parar()
        self.gateway.parar()

    def req(self, metodo, caminho, corpo=None, cabecalhos=None):
        c = http.client.HTTPConnection("127.0.0.1", self.porta, timeout=15)
        c.request(metodo, caminho, body=json.dumps(corpo) if corpo is not None else None,
                  headers={"Content-Type": "application/json", **(cabecalhos or {})})
        r = c.getresponse()
        dados = r.read()
        c.close()
        return r.status, (json.loads(dados) if dados else None), r

    def parado(self):
        return self.req("GET", "/api/v1/metricas")[1]["ocioso"]


class _ComCluster(unittest.TestCase):
    def setUp(self):
        self.c = Cluster()

    def tearDown(self):
        self.c.parar()

    def criar(self, i, **extra):
        s, n, _ = self.c.req("POST", "/api/v1/notificacoes", notif(i, **extra))
        self.assertEqual(s, 202, n)
        pid = ate(lambda: (self.c.req("GET", f"/api/v1/notificacoes/{n['notificacao_id']}")[1] or {}).get("pedido_id"))
        self.assertIsNotNone(pid)
        return pid

    def pedido(self, pid):
        return self.c.req("GET", f"/api/v1/pedidos/{pid}")[1]

    def auditoria_ok(self):
        a = self.c.req("GET", "/api/v1/auditoria?espera=10")[1]
        self.assertTrue(a["ok"], a["violacoes"])
        self.assertTrue(a["verificacao_cruzada"], "a auditoria não conseguiu ver o sistema parado")
        self.assertTrue(a["oraculo_executado"])
        return a


class TestFluxoDistribuido(_ComCluster):
    def test_ponta_a_ponta(self):
        s, n, r = self.c.req("POST", "/api/v1/notificacoes", notif(1))
        self.assertEqual((s, n["status"]), (202, "PENDENTE"))
        self.assertEqual(r.getheader("X-Rota-Servico"), "gateway-teste")
        pid = ate(lambda: (self.c.req("GET", f"/api/v1/notificacoes/{n['notificacao_id']}")[1] or {}).get("pedido_id"))
        # o pedido nasce em Pedidos, vai para a Frota pela fila e a atribuição volta pela outra fila
        p = ate(lambda: (lambda p: p if p["entregador_responsavel_id"] else None)(self.pedido(pid)))
        self.assertEqual(p["status"], "NO_PRAZO")
        self.assertEqual(p["versao_atribuicao"], 1)
        origem = p["entregador_responsavel_id"]
        destino = next(e for e in ("ent-joao", "ent-marcia") if e != origem)

        s, p = self.c.req("POST", f"/api/v1/pedidos/{pid}/redespacho", {"entregador_destino": destino})[:2]
        self.assertEqual((s, p["entregador_responsavel_id"], p["versao_atribuicao"]), (200, destino, 2))
        ate(lambda: self.pedido(pid)["versao_atribuicao"] == 2)

        s, e = self.c.req("POST", f"/api/v1/pedidos/{pid}/entrega",
                          {"entregador_id": origem, "codigo_confirmacao": "X"})[:2]
        self.assertEqual((s, e["erro"]["codigo"]), (409, "CONFLITO"))      # o antigo não pode confirmar
        corpo = {"entregador_id": destino, "codigo_confirmacao": "FOTO-1"}
        s, p = self.c.req("POST", f"/api/v1/pedidos/{pid}/entrega", corpo)[:2]
        self.assertEqual((s, p["status"]), (200, "ENTREGUE"))
        s, p = self.c.req("POST", f"/api/v1/pedidos/{pid}/entrega", corpo)[:2]  # idempotente
        self.assertEqual((s, p["status"]), (200, "ENTREGUE"))
        ents = {e["entregador_id"]: e["pedidos_em_aberto"] for e in self.c.req("GET", "/api/v1/entregadores")[1]["entregadores"]}
        self.assertEqual(sum(ents.values()), 0)                           # a vaga foi liberada na Frota
        tipos = [a["tipo"] for a in self.c.req("GET", "/api/v1/alertas")[1]["alertas"]]
        self.assertIn("PEDIDO_REDESPACHADO", tipos)
        self.auditoria_ok()

    def test_mesma_notificacao_em_rajada_gera_um_pedido(self):
        respostas = []

        def enviar():
            respostas.append(self.c.req("POST", "/api/v1/notificacoes", notif(7))[:2])
        ts = [threading.Thread(target=enviar) for _ in range(20)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual({s for s, _ in respostas}, {202})
        self.assertEqual(len({n["notificacao_id"] for _, n in respostas}), 1)   # id determinístico
        nid = respostas[0][1]["notificacao_id"]
        n = ate(lambda: (lambda n: n if n.get("duplicatas_recebidas") == 19 else None)(
            self.c.req("GET", f"/api/v1/notificacoes/{nid}")[1]))
        self.assertIsNotNone(n)
        self.assertEqual(self.c.req("GET", "/api/v1/metricas")[1]["pedidos"], 1)
        self.auditoria_ok()

    def test_fila_de_espera_atende_o_mais_urgente(self):
        # capacidade total da frota de demonstração = 15
        for i in range(15):
            self.criar(i)
        self.assertTrue(ate(self.c.parado))
        tarde = self.criar(100, preparo=60)
        cedo = self.criar(101, preparo=5)
        self.assertTrue(ate(self.c.parado))
        self.assertIsNone(self.pedido(tarde)["entregador_responsavel_id"])
        um = self.c.req("GET", "/api/v1/pedidos?limite=1&entregador=ent-joao")[1]["pedidos"][0]
        s = self.c.req("POST", f"/api/v1/pedidos/{um['pedido_id']}/entrega",
                       {"entregador_id": "ent-joao", "codigo_confirmacao": "ok"})[0]
        self.assertEqual(s, 200)
        self.assertEqual(ate(lambda: self.pedido(cedo)["entregador_responsavel_id"]), "ent-joao")
        self.assertIsNone(self.pedido(tarde)["entregador_responsavel_id"])
        tipos = [a["tipo"] for a in self.c.req("GET", "/api/v1/alertas")[1]["alertas"]]
        self.assertIn("PEDIDO_AGUARDANDO_ENTREGADOR", tipos)
        self.assertIn("PEDIDO_DESPACHADO", tipos)
        self.auditoria_ok()

    def test_recalculo_de_transito_chega_na_frota(self):
        pid = self.criar(1)
        antes = self.pedido(pid)["hora_limite_entrega"]
        s = self.c.req("POST", "/api/v1/transito/janelas", {"inicio": "2026-09-21T11:00:00-03:00",
                                                           "fim": "2026-09-21T12:00:00-03:00",
                                                           "tipo": "PICO", "motivo": "almoço"})[0]
        self.assertEqual(s, 202)
        depois = ate(lambda: (lambda p: p["hora_limite_entrega"] if p["transito_versao"] == 2 else None)(self.pedido(pid)))
        self.assertGreater(depois, antes)
        ate(self.c.parado)
        with self.c.frota._lock:
            self.assertEqual(self.c.frota._pedidos[pid].hora_limite.isoformat(), depois)
        self.auditoria_ok()


class TestMensageria(_ComCluster):
    def test_broker_fora_gateway_recusa_com_503_e_nada_se_perde(self):
        self.c.broker.disponivel = False
        s, e, r = self.c.req("POST", "/api/v1/notificacoes", notif(1))
        self.assertEqual((s, e["erro"]["codigo"]), (503, "SISTEMA_SOBRECARREGADO"))
        self.assertEqual(r.getheader("Retry-After"), "1")
        self.c.broker.disponivel = True
        self.criar(1)                                    # o reenvio do cliente funciona
        self.assertTrue(ate(self.c.parado))
        self.assertEqual(self.c.req("GET", "/api/v1/metricas")[1]["pedidos"], 1)

    def test_frota_parada_eventos_esperam_na_fila(self):
        self.c.frota.parar_consumo()
        pids = [self.criar(i) for i in range(5)]
        self.assertEqual(ate(lambda: self.c.broker.profundidade(FILA_FROTA) == 5), True)
        self.assertTrue(all(self.pedido(p)["entregador_responsavel_id"] is None for p in pids))
        self.c.frota.iniciar_consumo()                    # o consumidor volta
        self.assertTrue(ate(lambda: all(self.pedido(p)["entregador_responsavel_id"] for p in pids)))
        self.assertEqual(self.c.broker.profundidade(FILA_FROTA), 0)
        self.auditoria_ok()

    def test_anuncio_adiado_quando_o_broker_cai_e_republicado_depois(self):
        self.c.frota.parar_consumo()
        self.c.pedidos._barramento.parar_consumo()
        v = mod_pedidos.validar_notificacao(notif(3))
        corpo = {**v, "hora_notificacao": v["hora_notificacao"].isoformat()}
        self.c.broker.disponivel = False                 # cai DEPOIS do consumo, antes do anúncio
        with self.assertLogs("rota.pedidos", "WARNING"):
            self.c.pedidos.ao_receber_notificacao(Mensagem(NOTIFICACAO_RECEBIDA, corpo, "m1", "teste"))
        self.assertEqual(self.c.pedidos.estatisticas()["anuncios_pendentes"], 1)
        self.c.broker.disponivel = True
        self.c.frota.iniciar_consumo()
        self.c.pedidos._barramento.consumir(mod_pedidos.FILA_PEDIDOS_FROTA, self.c.pedidos.ao_evento_frota)
        # ninguém reenviou a notificação: foi o monitor (caixa de saída) que republicou
        self.assertTrue(ate(lambda: self.c.pedidos.estatisticas()["anuncios_pendentes"] == 0))
        pid = self.c.req("GET", "/api/v1/pedidos")[1]["pedidos"][0]["pedido_id"]
        self.assertTrue(ate(lambda: self.pedido(pid)["entregador_responsavel_id"]))

    def test_mensagem_invalida_vai_para_a_fila_de_mortas(self):
        ruim = {"tipo": NOTIFICACAO_RECEBIDA, "versao_esquema": 1, "id": "x", "origem": "?",
                "dados": {**notif(9), "distancia_km": 999}}
        with self.assertLogs("rota.barramento", "ERROR") as logs:
            self.c.broker.publicar_bruto(FILA_NOTIFICACOES, b"isto nao e json")
            self.c.broker.publicar_bruto(FILA_NOTIFICACOES, json.dumps(ruim).encode(), NOTIFICACAO_RECEBIDA)
            self.assertTrue(ate(lambda: self.c.broker.profundidade(FILA_MORTAS) == 2))
        self.assertTrue(any("distancia_km" in linha for linha in logs.output))
        self.assertEqual(self.c.req("GET", "/api/v1/metricas")[1]["pedidos"], 0)

    def test_evento_fora_de_ordem_e_descartado(self):
        pid = self.criar(1)
        ate(lambda: self.pedido(pid)["versao_atribuicao"] == 1)
        evento = lambda v, e: Mensagem(PEDIDO_ATRIBUIDO, {"pedido_id": pid, "entregador_id": e, "versao": v,
                                                          "motivo": "redespacho"}, f"v{v}", "frota")
        self.c.pedidos.ao_evento_frota(evento(3, "ent-duda"))
        self.c.pedidos.ao_evento_frota(evento(2, "ent-caio"))      # chegou depois, mas é mais velho
        p = self.pedido(pid)
        self.assertEqual((p["entregador_responsavel_id"], p["versao_atribuicao"]), ("ent-duda", 3))


class TestBarramentoMemoria(unittest.TestCase):
    def test_falha_transitoria_reentrega_e_limite_manda_para_mortas(self):
        broker = BrokerMemoria()
        b = BarramentoMemoria(broker, "teste")
        tentativas = {"ok": 0, "sempre": 0}
        processadas = []

        def tratador(msg):
            chave = msg.dados["chave"]
            tentativas[chave] += 1
            if chave == "sempre" or tentativas[chave] == 1:
                raise RuntimeError("falha simulada")
            processadas.append((chave, msg.reentregue))
        with self.assertLogs("rota.barramento", "ERROR"):
            b.consumir(FILA_NOTIFICACOES, tratador)
            b.publicar(NOTIFICACAO_RECEBIDA, {"chave": "ok"})
            b.publicar(NOTIFICACAO_RECEBIDA, {"chave": "sempre"})
            self.assertTrue(ate(lambda: broker.profundidade(FILA_MORTAS) == 1))
            b.fechar()
        self.assertEqual(processadas, [("ok", True)])               # 2ª entrega, marcada como reentrega
        self.assertEqual(tentativas["sempre"], LIMITE_ENTREGAS)
        self.assertEqual(broker.profundidade(FILA_NOTIFICACOES), 0)


# =============================================================================== entrega final
class TestRecuperacaoAposQueda(unittest.TestCase):
    """Item 6: o serviço cai e volta lendo o disco, sem perder nem duplicar nada."""

    def setUp(self):
        self.pasta = tempfile.mkdtemp(prefix="rota-teste-")
        self.c = Cluster(pasta=self.pasta)

    def tearDown(self):
        self.c.parar()
        shutil.rmtree(self.pasta, ignore_errors=True)

    def criar(self, i, **extra):
        s, n, _ = self.c.req("POST", "/api/v1/notificacoes", notif(i, **extra))
        self.assertEqual(s, 202, n)
        return n["notificacao_id"]

    def test_pedidos_e_frota_reiniciam_com_o_estado_do_disco(self):
        nids = [self.criar(i) for i in range(20)]           # 15 atribuídos + 5 na fila de espera
        self.assertTrue(ate(self.c.parado))
        self.c.req("POST", "/api/v1/transito/janelas", {"inicio": "2026-09-21T11:00:00-03:00",
                                                       "fim": "2026-09-21T12:00:00-03:00",
                                                       "tipo": "PICO", "motivo": "almoço"})
        self.assertTrue(ate(self.c.parado))
        um = self.c.req("GET", "/api/v1/pedidos?entregador=ent-joao&limite=1")[1]["pedidos"][0]
        s = self.c.req("POST", f"/api/v1/pedidos/{um['pedido_id']}/entrega",
                       {"entregador_id": "ent-joao", "codigo_confirmacao": "ok"})[0]
        self.assertEqual(s, 200)
        self.assertTrue(ate(self.c.parado))
        antes = {p["pedido_id"]: p for p in self.c.req("GET", "/api/v1/pedidos?limite=100")[1]["pedidos"]}
        ents_antes = self.c.req("GET", "/api/v1/entregadores")[1]

        self.c.reiniciar("pedidos")
        self.c.reiniciar("frota")
        self.assertEqual(self.c.pedidos.recuperado["pedidos"], 20)
        self.assertEqual(self.c.frota.recuperado["pedidos"], 20)
        self.assertTrue(ate(self.c.parado))
        depois = {p["pedido_id"]: p for p in self.c.req("GET", "/api/v1/pedidos?limite=100")[1]["pedidos"]}
        for pid, p in antes.items():                         # nada mudou de valor
            for campo in ("hora_limite_entrega", "entregador_responsavel_id", "status", "transito_versao",
                          "versao_atribuicao", "entregue_em"):
                self.assertEqual(depois[pid][campo], p[campo], (pid, campo))
        self.assertEqual(self.c.req("GET", "/api/v1/entregadores")[1], ents_antes)
        self.assertEqual(self.c.req("GET", "/api/v1/transito")[1]["versao"], 2)
        self.assertTrue(self.c.req("GET", "/api/v1/alertas")[1]["alertas"])
        # a mesma notificação chegando de novo depois do restart continua sendo duplicata
        self.criar(0)
        n = ate(lambda: (lambda n: n if n["duplicatas_recebidas"] == 1 else None)(
            self.c.req("GET", f"/api/v1/notificacoes/{nids[0]}")[1]))
        self.assertIsNotNone(n)
        self.assertEqual(self.c.req("GET", "/api/v1/metricas")[1]["pedidos"], 20)
        a = self.c.req("GET", "/api/v1/auditoria")[1]
        self.assertTrue(a["ok"] and a["verificacao_cruzada"], a["violacoes"])

    def test_notificacoes_que_chegam_com_pedidos_fora_sao_processadas_na_volta(self):
        self.c.pedidos._barramento.parar_consumo()        # "pedidos fora do ar"
        nids = [self.criar(100 + i) for i in range(8)]     # o gateway continua aceitando (202)
        self.assertEqual(self.c.broker.profundidade(FILA_NOTIFICACOES), 8)
        self.c.reiniciar("pedidos")
        self.assertTrue(ate(lambda: all((self.c.req("GET", f"/api/v1/notificacoes/{n}")[1] or {}).get("pedido_id")
                                        for n in nids)))
        self.assertTrue(ate(self.c.parado))
        a = self.c.req("GET", "/api/v1/auditoria")[1]
        self.assertTrue(a["ok"] and a["verificacao_cruzada"], a["violacoes"])


class TestConflitosSimultaneos(_ComCluster):
    """Item 5: atualizações simultâneas sobre o mesmo dado. O dono (Frota) serializa, e as duas
    visões terminam iguais."""

    def disparar(self, funcoes):
        barreira = threading.Barrier(len(funcoes))
        resultados = [None] * len(funcoes)

        def rodar(i, f):
            barreira.wait()
            resultados[i] = f()
        ts = [threading.Thread(target=rodar, args=(i, f)) for i, f in enumerate(funcoes)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        return resultados

    def test_disputa_pela_ultima_vaga(self):
        for i in range(14):                                 # capacidade 15: sobra exatamente 1 vaga
            self.criar(i)
        self.assertTrue(ate(self.c.parado))
        ents = self.c.req("GET", "/api/v1/entregadores")[1]["entregadores"]
        livre = next(e["entregador_id"] for e in ents if e["pedidos_em_aberto"] < e["capacidade"])
        outros = [p["pedido_id"] for p in self.c.req("GET", "/api/v1/pedidos?limite=100")[1]["pedidos"]
                  if p["entregador_responsavel_id"] != livre][:10]
        res = self.disparar([lambda pid=pid: self.c.req("POST", f"/api/v1/pedidos/{pid}/redespacho",
                                                        {"entregador_destino": livre})[0] for pid in outros])
        self.assertEqual(sorted(res), [200] + [409] * 9)     # exatamente um leva a vaga
        ents = {e["entregador_id"]: e for e in self.c.req("GET", "/api/v1/entregadores")[1]["entregadores"]}
        self.assertEqual(ents[livre]["pedidos_em_aberto"], ents[livre]["capacidade"])
        self.auditoria_ok()

    def test_redespachos_e_confirmacoes_ao_mesmo_tempo_no_mesmo_pedido(self):
        pid = self.criar(1)
        original = ate(lambda: self.pedido(pid)["entregador_responsavel_id"])
        destinos = ["ent-marcia", "ent-duda", "ent-caio", "ent-joao"]
        fs = [lambda d=d: ("redespacho", d) + tuple(self.c.req(
                  "POST", f"/api/v1/pedidos/{pid}/redespacho", {"entregador_destino": d})[:2])
              for d in destinos * 2]
        fs += [lambda k=k: ("entrega", k) + tuple(self.c.req(
                   "POST", f"/api/v1/pedidos/{pid}/entrega",
                   {"entregador_id": original, "codigo_confirmacao": f"COD-{k}"})[:2]) for k in range(4)]
        res = self.disparar(fs)
        entregas_ok = [r for r in res if r[0] == "entrega" and r[2] == 200]
        self.assertLessEqual(len({r[3]["codigo_confirmacao"] for r in entregas_ok}), 1)   # no máximo um vence
        self.assertTrue(all(r[2] in (200, 409) for r in res), res)
        self.assertTrue(ate(self.c.parado))
        a = self.auditoria_ok()                              # Pedidos e Frota concordam no final
        final = self.pedido(pid)
        with self.c.frota._lock:
            pf = self.c.frota._pedidos[pid]
            dono = pf.entregador if pf.finalizado_por is None else pf.finalizado_por
            self.assertEqual(dono, final["entregador_responsavel_id"])
            self.assertEqual(pf.versao, final["versao_atribuicao"])
        self.assertEqual(a["pedidos"], 1)

    def test_dois_entregadores_confirmam_com_codigos_diferentes(self):
        pid = self.criar(2)
        dono = ate(lambda: self.pedido(pid)["entregador_responsavel_id"])
        res = self.disparar([lambda k=k: self.c.req("POST", f"/api/v1/pedidos/{pid}/entrega",
                                                    {"entregador_id": dono, "codigo_confirmacao": f"C{k}"})[0]
                             for k in range(6)])
        self.assertEqual(sorted(res), [200] + [409] * 5)
        self.auditoria_ok()


class TestSeguranca(unittest.TestCase):
    def setUp(self):
        self.c = Cluster(token="segredo-teste", token_admin="admin-teste")

    def tearDown(self):
        self.c.parar()

    def test_servico_interno_recusa_sem_token(self):
        porta = self.c.servidores["frota"].server_port
        con = http.client.HTTPConnection("127.0.0.1", porta, timeout=5)
        con.request("GET", "/api/v1/entregadores")
        r = con.getresponse()
        corpo = json.loads(r.read())
        con.close()
        self.assertEqual((r.status, corpo["erro"]["codigo"]), (401, "NAO_AUTORIZADO"))
        # pelo gateway (que manda o token) funciona; /health continua aberto
        self.assertEqual(self.c.req("GET", "/api/v1/entregadores")[0], 200)
        con = http.client.HTTPConnection("127.0.0.1", porta, timeout=5)
        con.request("GET", "/health")
        self.assertEqual(con.getresponse().status, 200)
        con.close()

    def test_rota_de_admin_exige_token(self):
        self.assertEqual(self.c.req("POST", "/api/v1/admin/relogio", {"minutos": 5})[0], 401)
        s, r, _ = self.c.req("POST", "/api/v1/admin/relogio", {"minutos": 5},
                             {"Authorization": "Bearer admin-teste"})
        self.assertEqual((s, r["agora"]), (200, "2026-09-21T11:05:00-03:00"))


if __name__ == "__main__":
    unittest.main()
