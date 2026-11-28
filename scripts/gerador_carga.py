"""Gerador de carga do benchmark do SISTEMA (item 4). Roda dentro da rede Docker:

    docker compose run --rm ferramentas scripts/gerador_carga.py --alvo balanceador:80 --n 5000
    docker compose run --rm ferramentas scripts/gerador_carga.py --alvo single:8080 --n 5000

Manda N notificações DISTINTAS (sem duplicatas: queremos medir trabalho útil), com C clientes
simultâneos, e mede:
  * aceite: latência de cada POST (p50/p95/p99) e vazão de aceite (notificações/s até o último 202);
  * fim a fim: tempo do primeiro envio até TODOS os pedidos estarem criados e o sistema parado
    (filas vazias, nada em processamento) -> vazão fim a fim (pedidos/s);
  * profundidade das filas ao longo do tempo (amostra a cada 100 ms): fila que cresce = o
    consumidor dela é o gargalo;
  * no distribuído, o tempo médio gasto em cada etapa (publicar no gateway; tratar cada mensagem
    em pedidos e na frota), lido das métricas dos serviços.
Resposta 429/502/503 é reenviada (como faria a plataforma) e contada à parte.
Saída: um JSON (em stdout ou --saida).
"""
import argparse
import http.client
import json
import random
import statistics
import sys
import threading
import time


def req(host, porta, metodo, caminho, corpo=None):
    c = http.client.HTTPConnection(host, porta, timeout=30)
    try:
        c.request(metodo, caminho, body=json.dumps(corpo) if corpo is not None else None,
                  headers={"Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"null")
    finally:
        c.close()


def notificacao(i, base):
    rnd = random.Random(base + i)
    return {"restaurante_id": f"rest-{i % 20:04d}", "numero_pedido": f"BENCH-{base + i:08d}",
            "plataforma": rnd.choice(["IFOOD", "UBEREATS", "RAPPI", "BALCAO"]),
            "hora_notificacao": "2026-09-21T12:00:00-03:00",
            "descricao": f"Pedido de benchmark {base + i}. Tempo estimado de preparo: {5 + i % 50} minutos.",
            "distancia_km": round(0.5 + (i * 7 % 450) / 10, 1),
            "prioridade": "EXPRESSA" if i % 7 == 0 else "PADRAO"}


def percentil(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(round(p / 100 * (len(v) - 1))))] if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--alvo", default="balanceador:80", help="host:porta")
    ap.add_argument("--n", type=int, default=5000)
    ap.add_argument("--clientes", type=int, default=32)
    ap.add_argument("--base", type=int, default=0, help="deslocamento dos números de pedido")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--saida")
    a = ap.parse_args()
    host, porta = a.alvo.rsplit(":", 1)
    porta = int(porta)

    m0 = req(host, porta, "GET", "/api/v1/metricas")[1]
    distribuido = "servicos" in m0
    pedidos_antes = m0["pedidos"]
    latencias, status, reenvios = [], {}, [0]
    lk = threading.Lock()
    fatias = [list(range(k, a.n, a.clientes)) for k in range(a.clientes)]
    barreira = threading.Barrier(a.clientes + 1)
    fim_aceite = [0.0]

    def cliente(indices):
        local, st, re = [], {}, 0
        barreira.wait()
        for i in indices:
            corpo = notificacao(i, a.base)
            while True:
                t0 = time.perf_counter()
                try:
                    s, _ = req(host, porta, "POST", "/api/v1/notificacoes", corpo)
                except OSError:
                    s = "erro_conexao"
                local.append(time.perf_counter() - t0)
                st[s] = st.get(s, 0) + 1
                if s in (202, 200):
                    break
                re += 1
                time.sleep(0.05)
        with lk:
            latencias.extend(local)
            for k, v in st.items():
                status[k] = status.get(k, 0) + v
            reenvios[0] += re
            fim_aceite[0] = max(fim_aceite[0], time.perf_counter())

    ts = [threading.Thread(target=cliente, args=(f,)) for f in fatias]
    for t in ts:
        t.start()
    amostras = []
    parar_amostras = threading.Event()

    def amostrar():
        while not parar_amostras.is_set():
            try:
                m = req(host, porta, "GET", "/api/v1/metricas")[1]
                if distribuido:
                    amostras.append({"t": time.perf_counter(), **{k: v for k, v in m["filas"].items()}})
                else:
                    amostras.append({"t": time.perf_counter(), "fila_ingestao": m["fila_ingestao"],
                                     "fila_despacho": m["fila_despacho"]})
            except (OSError, KeyError):
                pass
            parar_amostras.wait(0.1)

    amostrador = threading.Thread(target=amostrar, daemon=True)
    barreira.wait()
    inicio = time.perf_counter()
    amostrador.start()
    for t in ts:
        t.join()

    limite = time.monotonic() + a.timeout
    while time.monotonic() < limite:
        m = req(host, porta, "GET", "/api/v1/metricas")[1]
        pronto = m["pedidos"] >= pedidos_antes + a.n and (
            m.get("ocioso") if distribuido else (m["fila_ingestao"] == 0 and m["fila_despacho"] == 0
                                                 and not m["recalculo_pendente"]))
        if pronto:
            break
        time.sleep(0.05)
    else:
        sys.exit("tempo esgotado esperando o processamento terminar")
    fim = time.perf_counter()
    parar_amostras.set()

    t_aceite, t_total = fim_aceite[0] - inicio, fim - inicio
    profundidade_max = {}
    for s in amostras:
        for k, v in s.items():
            if k != "t" and isinstance(v, int):
                profundidade_max[k] = max(profundidade_max.get(k, 0), v)
    resultado = {
        "modo": "distribuido" if distribuido else "single-node", "n": a.n, "clientes": a.clientes,
        "aceite": {"tempo_s": t_aceite, "vazao_por_s": a.n / t_aceite,
                   "latencia_ms": {"p50": percentil(latencias, 50) * 1e3, "p95": percentil(latencias, 95) * 1e3,
                                   "p99": percentil(latencias, 99) * 1e3, "media": statistics.mean(latencias) * 1e3},
                   "status": {str(k): v for k, v in status.items()}, "reenvios": reenvios[0]},
        "fim_a_fim": {"tempo_s": t_total, "vazao_por_s": a.n / t_total},
        "profundidade_maxima": profundidade_max,
        "atraso_do_processamento_s": t_total - t_aceite,
    }
    if distribuido:
        c_ped = m["detalhes"]["pedidos"]["contadores"]
        c_fro = m["detalhes"]["frota"]["contadores"]
        etapas = {}
        for nome, c in (("pedidos", c_ped), ("frota", c_fro)):
            for k, v in c.items():
                if k.startswith("tratamento_us:"):
                    fila = k.split(":", 1)[1]
                    n = c.get(f"tratadas:{fila}", 0)
                    if n:
                        etapas[f"tratar {fila} ({nome})"] = {"media_ms": v / n / 1e3, "mensagens": n}
        g = m["gateway"]["contadores"]       # só a réplica que respondeu: amostra de metade do tráfego
        if g.get("notificacoes_publicadas"):
            etapas["publicar no broker (gateway)"] = {"media_ms": g["publicacao_us"] / g["notificacoes_publicadas"] / 1e3,
                                                      "mensagens": g["notificacoes_publicadas"]}
        resultado["etapas"] = etapas
    texto = json.dumps(resultado, ensure_ascii=False, indent=2)
    if a.saida:
        with open(a.saida, "w", encoding="utf-8") as f:
            f.write(texto)
    print(texto)


if __name__ == "__main__":
    main()
