"""Demonstração do item 6 (tolerância a falhas), COM CARGA CONTÍNUA e com os logs gravados.

    docker compose up -d --wait
    python scripts/demo_falhas.py [--porta 8080] [--direto]

Enquanto 4 "plataformas" mandam notificações sem parar (e reenviam se recebem erro, como um
webhook de verdade), derrubamos de propósito, um de cada vez:
  1. uma réplica do gateway (crash do processo)        -> o nginx manda tudo para a outra
  2. o serviço de pedidos (crash, SIGKILL)             -> o gateway segue aceitando; a fila
                                                          segura; o Docker reinicia; o estado
                                                          volta do SQLite; a fila é drenada
  3. o serviço de frota (crash, SIGKILL)               -> idem, com as agendas e a fila de espera
  4. o nó do RabbitMQ que é LÍDER da fila de notificações -> os outros 2 elegem outro líder;
                                                          os clientes reconectam em outro nó
No fim: TODA notificação que recebeu 202 virou pedido (nenhuma perdida, nenhuma duplicada) e a
auditoria cruzada fecha. Os logs da execução vão para docs/evidencias/.

"Crash" aqui é matar o processo do serviço com SIGKILL dentro do container (não há desligamento
gracioso: é como falta de memória ou um bug fatal). O Docker vê o container morrer e o reinicia
sozinho (restart: unless-stopped). Um `docker kill` NÃO serviria: o Docker o trata como parada
manual e não reinicia.
"""
import argparse
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8")
RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ap = argparse.ArgumentParser()
ap.add_argument("--porta", type=int, default=int(os.environ.get("ROTA_PORTA_HOST") or 8080))
ap.add_argument("--direto", action="store_true")
ap.add_argument("--clientes", type=int, default=4)
A = ap.parse_args()

CRASH = ("import os; [os.kill(int(p), 9) for p in os.listdir('/proc') if p.isdigit() and int(p) != os.getpid() "
         "and b'rota.distribuido' in open('/proc/%s/cmdline' % p, 'rb').read()]")


def req(metodo, caminho, corpo=None, timeout=10):
    c = http.client.HTTPConnection("127.0.0.1", A.porta, timeout=timeout)
    try:
        c.request(metodo, caminho, body=json.dumps(corpo) if corpo is not None else None,
                  headers={"Content-Type": "application/json"})
        r = c.getresponse()
        bruto = r.read()
        try:
            corpo = json.loads(bruto or b"null")
        except ValueError:          # ex.: página HTML do nginx num 502 (a réplica morreu no meio)
            corpo = None
        return r.status, corpo, r.getheader("X-Rota-Servico")
    finally:
        c.close()


def compose(*args, capturar=False):
    r = subprocess.run(["docker", "compose", *args], cwd=RAIZ, capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0 and not capturar:
        sys.exit(f"docker compose {' '.join(args)} falhou: {r.stderr.strip()}")
    return r.stdout


def passo(titulo):
    print(f"\n\033[1m▶ {titulo}\033[0m", end="")
    print() if A.direto else input("  [Enter]")


def esperar(cond, timeout=120, rotulo="condição"):
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        try:
            if cond():
                return True
        except (OSError, KeyError, TypeError, ValueError):
            pass
        time.sleep(0.5)
    sys.exit(f"   ✗ tempo esgotado esperando: {rotulo}")


def metricas():
    return req("GET", "/api/v1/metricas")[1]


def servico_ok(nome):
    return next(s["ok"] for s in metricas()["servicos"] if s["nome"] == nome)


def reinicios(servico):
    cid = compose("ps", "-q", servico).strip()
    return int(subprocess.run(["docker", "inspect", "-f", "{{.RestartCount}}", cid], capture_output=True,
                              text=True).stdout.strip() or 0)


def saudavel(servico):
    cid = compose("ps", "-q", servico).strip()
    return subprocess.run(["docker", "inspect", "-f", "{{.State.Health.Status}}", cid], capture_output=True,
                          text=True).stdout.strip() == "healthy"


class Carga:
    """Plataformas mandando notificações sem parar; reenviam em 429/502/503/erro de conexão."""

    def __init__(self, clientes, base):
        self.base, self.clientes = base, clientes
        self.aceitas: set[str] = set()
        self.reenvios = 0
        self.erros: dict[str, int] = {}
        self.lk = threading.Lock()
        self.parar = threading.Event()
        self.ts = [threading.Thread(target=self._rodar, args=(k,), daemon=True) for k in range(clientes)]

    def _rodar(self, k):
        i = 0
        while not self.parar.is_set():
            n = self.base + k * 1_000_000 + i
            corpo = {"restaurante_id": f"rest-{n % 20:04d}", "numero_pedido": f"FALHA-{n:09d}",
                     "plataforma": "IFOOD", "hora_notificacao": "2026-09-21T11:30:00-03:00", "distancia_km": 4.0,
                     "descricao": f"Pedido durante falhas {n}. Tempo de preparo: 25 minutos."}
            while True:                                   # o webhook insiste até receber 2xx
                try:
                    s, r, _ = req("POST", "/api/v1/notificacoes", corpo)
                except OSError as e:
                    s, r = type(e).__name__, None
                if s in (200, 202) and r:
                    with self.lk:
                        self.aceitas.add(r["notificacao_id"])
                    break
                with self.lk:
                    self.reenvios += 1
                    self.erros[str(s)] = self.erros.get(str(s), 0) + 1
                time.sleep(0.2)
            i += 1
            time.sleep(0.1)        # ~30 notificações/s no total: abaixo da capacidade de consumo (doc 09)

    def iniciar(self):
        for t in self.ts:
            t.start()

    def encerrar(self):
        self.parar.set()
        for t in self.ts:
            t.join()

    def resumo(self):
        with self.lk:
            return len(self.aceitas), self.reenvios, dict(self.erros)


def derrubar(servico):
    """Crash de verdade: SIGKILL no processo do serviço, dentro do container."""
    compose("exec", "-T", servico, "python", "-c", CRASH, capturar=True)


def lider(fila):
    for no in ("rabbitmq-1", "rabbitmq-2", "rabbitmq-3"):
        saida = compose("exec", "-T", no, "rabbitmqctl", "-q", "list_queues", "name", "leader", capturar=True)
        for linha in saida.splitlines():
            partes = linha.split()
            if len(partes) == 2 and partes[0] == fila:
                return partes[1].split("@")[1]
    return None


def main():
    try:
        req("GET", "/health")
    except OSError:
        sys.exit(f"nada em 127.0.0.1:{A.porta}; suba antes: docker compose up -d --wait")
    inicio = datetime.now(timezone.utc)
    carga = Carga(A.clientes, int(time.time()) % 100000 * 10)
    pedidos_antes = metricas()["pedidos"]

    passo(f"0. {A.clientes} plataformas começam a mandar notificações sem parar")
    carga.iniciar()
    time.sleep(3)
    print(f"   aceitas até agora: {carga.resumo()[0]}")

    passo("1. Derrubamos a réplica gateway-1 (crash do processo)")
    r0 = reinicios("gateway-1")
    derrubar("gateway-1")
    time.sleep(3)
    quem = {req("GET", "/health")[2] for _ in range(6)}
    print(f"   enquanto ela reinicia, o balanceador manda tudo para: {sorted(quem)}")
    esperar(lambda: reinicios("gateway-1") > r0 and saudavel("gateway-1"), rotulo="gateway-1 voltar")
    print(f"   o Docker reiniciou o gateway-1 sozinho (reinícios: {reinicios('gateway-1')}); "
          f"aceitas={carga.resumo()[0]} reenvios={carga.resumo()[1]} erros vistos={carga.resumo()[2]}")

    for servico, fila in (("pedidos", "pedidos.notificacoes"), ("frota", "frota.pedidos")):
        n = 2 if servico == "pedidos" else 3
        passo(f"{n}. Derrubamos o serviço de {servico} (SIGKILL) com a carga rodando")
        r0 = reinicios(servico)
        derrubar(servico)
        time.sleep(2)
        m = metricas()
        print(f"   {servico} fora: painel={'fora' if not servico_ok(servico) else 'ok'}; o gateway continua "
              f"aceitando (aceitas={carga.resumo()[0]}); {fila}={m['filas'][fila]} esperando")
        esperar(lambda: reinicios(servico) > r0 and saudavel(servico), rotulo=f"{servico} voltar")
        m = metricas()
        rec = m["detalhes"][servico]["recuperado_do_disco"]
        print(f"   o Docker reiniciou o {servico}; ele recuperou do disco: {rec}")
        antes_fila, antes_proc = m["filas"][fila], m["detalhes"][servico]["mensagens_processadas"]
        time.sleep(5)
        m = metricas()
        print(f"   voltou a consumir: {m['detalhes'][servico]['mensagens_processadas'] - antes_proc} mensagens em 5 s; "
              f"{fila}: {antes_fila} -> {m['filas'][fila]} (a carga continua chegando)")

    passo("4. Derrubamos o nó do RabbitMQ que é LÍDER da fila de notificações")
    no = lider("pedidos.notificacoes")
    print(f"   líder atual de pedidos.notificacoes: {no}")
    compose("kill", no)                                   # o nó inteiro: 'cai a máquina'
    time.sleep(5)
    novo = lider("pedidos.notificacoes")
    print(f"   {no} fora do ar; novo líder eleito pelos 2 nós restantes (Raft): {novo}")
    a0 = carga.resumo()[0]
    time.sleep(5)
    print(f"   a carga continua: aceitas {a0} -> {carga.resumo()[0]} em 5 s, com 2 de 3 nós")
    compose("start", no)
    esperar(lambda: saudavel(no), timeout=180, rotulo=f"{no} voltar")
    print(f"   {no} voltou e reentrou no cluster")

    passo("5. Paramos a carga e conferimos: alguma notificação aceita se perdeu? alguma duplicou?")
    carga.encerrar()
    aceitas, reenvios, erros = carga.resumo()
    esperar(lambda: metricas()["ocioso"], timeout=300, rotulo="sistema parado")
    faltando = [nid for nid in carga.aceitas if req("GET", f"/api/v1/notificacoes/{nid}")[0] != 200]
    m = metricas()
    novos = m["pedidos"] - pedidos_antes
    print(f"   notificações aceitas (202): {aceitas}; reenvios feitos pelas plataformas: {reenvios} {erros}")
    print(f"   aceitas e não encontradas depois: {len(faltando)}   pedidos novos: {novos} "
          f"(esperado {aceitas}: nenhuma perda e nenhuma duplicata)")
    a = req("GET", "/api/v1/auditoria", timeout=60)[1]
    print(f"   auditoria: ok={a['ok']} verificação cruzada={a['verificacao_cruzada']} violações={a['violacoes'][:3]}")

    os.makedirs(os.path.join(RAIZ, "docs", "evidencias"), exist_ok=True)
    arq = os.path.join(RAIZ, "docs", "evidencias", f"demo-falhas-{inicio:%Y%m%d-%H%M%S}.log")
    logs = compose("logs", "--no-color", "--timestamps", "--since", inicio.isoformat(), capturar=True)
    with open(arq, "w", encoding="utf-8", newline="\n") as f:
        f.write(logs)
    chave = ("recuperado", "reconectando", "consumindo a fila", "perdida", "ouvindo", "encerr", "rejeitada")
    print(f"\n   logs completos da execução: {os.path.relpath(arq, RAIZ)}; trechos-chave:")
    for linha in logs.splitlines():
        if any(k in linha for k in chave) and "rabbitmq" not in linha.split("|")[0]:
            print("   " + linha[:200])
    ok = not faltando and novos == aceitas and a["ok"]
    print("\nRESULTADO:", "OK — nada perdido, nada duplicado, sistema consistente" if ok else "FALHA")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
