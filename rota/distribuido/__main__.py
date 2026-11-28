"""Sobe UM serviço do rota distribuído:

    python -m rota.distribuido gateway  [--porta 8080] [--pedidos-url ...] [--frota-url ...]
    python -m rota.distribuido pedidos  [--porta 8081] [--frota-url ...] [--relogio-simulado ...]
    python -m rota.distribuido frota    [--porta 8082]

Toda opção também pode vir de variável de ambiente (é assim que o docker-compose configura):
ROTA_AMQP_URL, ROTA_NOME, ROTA_HOST, ROTA_PORTA, ROTA_PEDIDOS_URL, ROTA_FROTA_URL, ROTA_PARES,
ROTA_RELOGIO_SIMULADO, ROTA_RESTAURANTES, ROTA_CONSUMIDORES, ROTA_LOG, ROTA_DADOS,
ROTA_PROCESSOS_RECALCULO, ROTA_TOKEN_INTERNO, ROTA_TOKEN_ADMIN.
"""
import argparse
import logging
import os
import signal
import threading
from datetime import datetime

from ..http_api import REQUEST_ID, ServidorComPool
from ..relogio import BRT
from ..seed import popular_entregadores, popular_restaurantes
from .barramento import BarramentoRabbit


def _env(nome, padrao=None):
    v = os.environ.get(nome)
    return v if v not in (None, "") else padrao


class _FiltroRequestId(logging.Filter):
    """Põe o X-Request-Id da requisição (ou o correlation_id da mensagem) em cada linha de log:
    o mesmo id aparece no gateway, no pedidos e na frota — dá para seguir um pedido pelos logs."""

    def filter(self, record):
        record.rid = REQUEST_ID.get() or "-"
        return True


def _argumentos(argv):
    ap = argparse.ArgumentParser(prog="python -m rota.distribuido",
                                 description="rota distribuído — sobe um serviço")
    sub = ap.add_subparsers(dest="servico", required=True)
    portas = {"gateway": 8080, "pedidos": 8081, "frota": 8082}
    parsers = {}
    for nome in ("gateway", "pedidos", "frota"):
        p = sub.add_parser(nome)
        p.add_argument("--nome", default=_env("ROTA_NOME", nome), help="nome desta instância (logs e painel)")
        p.add_argument("--host", default=_env("ROTA_HOST", "127.0.0.1"))
        p.add_argument("--porta", type=int, default=int(_env("ROTA_PORTA", portas[nome])))
        p.add_argument("--http-workers", type=int, default=int(_env("ROTA_HTTP_WORKERS", 32)))
        p.add_argument("--amqp", default=_env("ROTA_AMQP_URL", "amqp://guest:guest@127.0.0.1:5672/%2F"),
                       help="URL do RabbitMQ")
        p.add_argument("--log", default=_env("ROTA_LOG", "INFO"))
        p.add_argument("--token-interno", default=_env("ROTA_TOKEN_INTERNO"),
                       help="segredo compartilhado entre os serviços (cabeçalho X-Rota-Token)")
        if nome != "gateway":
            p.add_argument("--dados", default=_env("ROTA_DADOS"),
                           help="pasta do SQLite do serviço (sem ela, o estado fica só em memória)")
        parsers[nome] = p
    g = parsers["gateway"]
    g.add_argument("--pedidos-url", default=_env("ROTA_PEDIDOS_URL", "http://127.0.0.1:8081"))
    g.add_argument("--frota-url", default=_env("ROTA_FROTA_URL", "http://127.0.0.1:8082"))
    g.add_argument("--pares", default=_env("ROTA_PARES", ""),
                   help="outras réplicas do gateway: nome=url,nome=url (só para o painel)")
    g.add_argument("--token-admin", default=_env("ROTA_TOKEN_ADMIN"),
                   help="exigido em /api/v1/admin/* (Authorization: Bearer <token>)")
    pe = parsers["pedidos"]
    pe.add_argument("--frota-url", default=_env("ROTA_FROTA_URL", "http://127.0.0.1:8082"))
    pe.add_argument("--consumidores", type=int, default=int(_env("ROTA_CONSUMIDORES", 4)))
    pe.add_argument("--restaurantes", type=int, default=int(_env("ROTA_RESTAURANTES", 20)))
    pe.add_argument("--relogio-simulado", default=_env("ROTA_RELOGIO_SIMULADO"), metavar="AAAA-MM-DDTHH:MM")
    pe.add_argument("--janela-risco", type=int, default=10)
    pe.add_argument("--intervalo-monitor", type=float, default=1.0)
    pe.add_argument("--processos-recalculo", type=int,
                    default=int(_env("ROTA_PROCESSOS_RECALCULO", min(os.cpu_count() or 1, 8))),
                    help="processos do recálculo paralelo (0 ou 1 = sequencial)")
    fr = parsers["frota"]
    fr.add_argument("--consumidores", type=int, default=int(_env("ROTA_CONSUMIDORES", 2)))
    return ap.parse_args(argv)


def main(argv=None) -> None:
    a = _argumentos(argv)
    manipulador = logging.StreamHandler()
    manipulador.addFilter(_FiltroRequestId())
    manipulador.setFormatter(logging.Formatter(
        f"%(asctime)s %(levelname)-5s {a.nome} [%(threadName)s] rid=%(rid)s %(name)s: %(message)s"))
    logging.basicConfig(level=a.log.upper(), handlers=[manipulador])
    # o pika registra como ERROR cada conexão que cai; para nós isso é esperado (o broker reinicia,
    # um container é pausado) e já vira um WARNING nosso com o que será feito ("reconectando...")
    logging.getLogger("pika").setLevel(logging.CRITICAL)

    barramento = BarramentoRabbit(a.amqp, origem=a.nome)
    barramento.declarar_topologia()

    repositorio = None
    if getattr(a, "dados", None):
        from .persistencia import Repositorio
        repositorio = Repositorio(os.path.join(a.dados, f"{a.servico}.db"))

    if a.servico == "gateway":
        from .gateway import ROTAS, Gateway
        pares = dict(p.split("=", 1) for p in a.pares.split(",") if "=" in p)
        servico = Gateway(barramento, a.pedidos_url, a.frota_url, nome=a.nome, pares=pares,
                          token_interno=a.token_interno, token_admin=a.token_admin)
        token_servidor = None                    # o gateway é a porta pública
    elif a.servico == "pedidos":
        from .pedidos import ROTAS, RelogioSimuladoPersistente, ServicoPedidos
        relogio = None
        if a.relogio_simulado:
            relogio = RelogioSimuladoPersistente(datetime.fromisoformat(a.relogio_simulado).replace(tzinfo=BRT))
        servico = ServicoPedidos(barramento, a.frota_url, relogio, nome=a.nome, consumidores=a.consumidores,
                                 janela_risco_min=a.janela_risco, intervalo_monitor=a.intervalo_monitor,
                                 repositorio=repositorio, processos_recalculo=a.processos_recalculo,
                                 token_interno=a.token_interno)
        if not servico.listar_restaurantes():    # disco vazio: primeira subida
            popular_restaurantes(servico, a.restaurantes)
        servico.iniciar()
        token_servidor = a.token_interno
    else:
        from .frota import ROTAS, ServicoFrota
        servico = ServicoFrota(barramento, nome=a.nome, consumidores=a.consumidores, repositorio=repositorio)
        if not servico.listar_entregadores():
            popular_entregadores(servico)
        servico.iniciar()
        token_servidor = a.token_interno

    servidor = ServidorComPool((a.host, a.porta), servico, workers=a.http_workers, rotas=ROTAS,
                               nome_servico=a.nome, token=token_servidor)
    threading.Thread(target=servidor.serve_forever, name="http-aceitador", daemon=True).start()
    logging.info("%s (%s) ouvindo em http://%s:%d", a.nome, a.servico, a.host, servidor.server_port)

    parar = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: parar.set())     # docker stop manda SIGTERM
    try:
        while not parar.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    signal.signal(signal.SIGINT, lambda *_: logging.warning("já estou encerrando"))
    signal.signal(signal.SIGTERM, lambda *_: logging.warning("já estou encerrando"))
    logging.info("encerrando: parando de aceitar requisições...")
    servidor.shutdown()
    servidor.server_close()
    servico.parar()
    logging.info("encerrado")


if __name__ == "__main__":
    main()
