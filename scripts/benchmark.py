"""Orquestra o benchmark completo (itens 3 e 4) e gera docs/bench/RESULTADOS.md.

    python scripts/benchmark.py tudo            # ~25 min; ou um por vez:
    python scripts/benchmark.py paralelo        # recálculo isolado: sequencial x 1..16 processos
    python scripts/benchmark.py recalculo       # recálculo DENTRO do serviço: 1 x 8 processos
    python scripts/benchmark.py sistema         # vazão/latência: single-node x distribuído
    python scripts/benchmark.py relatorio       # só regenera o RESULTADOS.md a partir dos JSON

Roda no host (precisa do `docker compose`). Os clientes de carga rodam DENTRO da rede Docker
(serviço `ferramentas`), para o número não medir o encaminhamento de portas do Docker Desktop.
Cada repetição do benchmark de sistema começa com o estado ZERADO (down -v / up).
"""
import argparse
import http.client
import json
import os
import statistics
import subprocess
import sys
import time

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BENCH = os.path.join(RAIZ, "docs", "bench")
PORTA = int(os.environ.get("ROTA_PORTA_HOST") or 8080)


def sh(*args, env=None, capturar=False):
    print("  $", " ".join(args), flush=True)
    for tentativa in range(3):    # o Docker Desktop às vezes devolve 500 na própria API (E33)
        r = subprocess.run(args, cwd=RAIZ, env={**os.environ, **(env or {})}, text=True,
                           capture_output=capturar, encoding="utf-8")
        if r.returncode == 0 or args[:3] != ("docker", "compose", "up"):
            break
        print(f"  (falhou; nova tentativa {tentativa + 2}/3)", flush=True)
        time.sleep(5)
    if r.returncode != 0:
        if capturar:
            print(r.stdout[-2000:], r.stderr[-2000:])
        sys.exit(f"comando falhou: {' '.join(args)}")
    return r.stdout if capturar else None


def req(metodo, caminho, corpo=None, cabecalhos=None):
    c = http.client.HTTPConnection("127.0.0.1", PORTA, timeout=60)
    c.request(metodo, caminho, body=json.dumps(corpo) if corpo is not None else None,
              headers={"Content-Type": "application/json", **(cabecalhos or {})})
    r = c.getresponse()
    dados = json.loads(r.read() or b"null")
    c.close()
    return r.status, dados


def esperar_parado(timeout=600):
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        try:
            if req("GET", "/api/v1/metricas")[1].get("ocioso"):
                return
        except OSError:
            pass
        time.sleep(0.5)
    sys.exit("o sistema não ficou parado a tempo")


def subir_limpo(env=None):
    sh("docker", "compose", "--profile", "referencia", "down", "-v", "--remove-orphans")
    sh("docker", "compose", "up", "-d", "--wait", "--wait-timeout", "300", env=env)


def ferramenta(*args):
    sh("docker", "compose", "run", "--rm", "ferramentas", *args)


# ------------------------------------------------------------------ benchmarks
def bench_paralelo(a):
    os.makedirs(BENCH, exist_ok=True)
    ferramenta("scripts/bench_paralelo.py", "--pedidos", str(a.pedidos_paralelo), "--repeticoes",
               str(a.repeticoes), "--processos", "1,2,4,6,8,12,16", "--saida", "docs/bench/paralelo.json")


def bench_recalculo(a):
    """O recálculo de verdade, no serviço: coleta (sob locks) + cálculo + aplicação (com SQLite).

    Para comparar 1 x 8 processos com o MESMO trabalho, cada medição é um recálculo FORÇADO de
    todos os pedidos em aberto com o mesmo trânsito (POST /api/v1/admin/recalculo). Declarar uma
    janela nova a cada medição faria o trânsito crescer e o custo junto. A ordem alterna
    (1,8 / 8,1 / ...) para que aquecimento térmico ou cache não favoreçam um dos lados."""
    resultados = []
    subir_limpo()
    ferramenta("scripts/gerador_carga.py", "--alvo", "balanceador:80", "--n", str(a.pedidos_recalculo),
               "--clientes", "32", "--base", "90000000")
    for k in range(12):                       # trânsito "carregado": picos e bloqueios na hora dos pedidos
        s, r = req("POST", "/api/v1/transito/janelas", {
            "inicio": f"2026-09-21T{12 + k // 4:02d}:{(k % 4) * 15:02d}:00-03:00",
            "fim": f"2026-09-21T{12 + k // 4:02d}:{(k % 4) * 15 + 10:02d}:00-03:00",
            "tipo": "BLOQUEIO" if k % 4 == 3 else "PICO", "motivo": f"benchmark {k}"})
        assert s == 202, r
    esperar_parado()
    token = os.environ.get("ROTA_TOKEN_ADMIN") or "troque-o-token-admin"
    for rep in range(a.repeticoes):
        for processos in ((1, 8) if rep % 2 == 0 else (8, 1)):
            esperar_parado()
            s, r = req("POST", "/api/v1/admin/recalculo", {"processos": processos},
                       {"Authorization": f"Bearer {token}"})
            assert s == 202, r
            limite = time.monotonic() + 600
            while time.monotonic() < limite:
                u = req("GET", "/api/v1/metricas")[1]["detalhes"]["pedidos"]["ultimo_recalculo"]
                if u and u.get("seq") == r["seq"]:
                    break
                time.sleep(0.2)
            print(f"    {processos} processo(s) #{rep + 1}: {u}", flush=True)
            resultados.append(u)
    req("POST", "/api/v1/admin/recalculo", {"processos": 8}, {"Authorization": f"Bearer {token}"})
    with open(os.path.join(BENCH, "recalculo.json"), "w", encoding="utf-8") as f:
        json.dump({"pedidos": a.pedidos_recalculo, "janelas": 12, "repeticoes": a.repeticoes,
                   "medicoes": resultados}, f, indent=2)


def bench_sistema(a):
    rodadas = []
    for rep in range(a.repeticoes_sistema):
        subir_limpo()
        sh("docker", "compose", "--profile", "referencia", "up", "-d", "--wait", "single")
        for modo, alvo in (("single-node", "single:8080"), ("distribuido", "balanceador:80")):
            saida = f"docs/bench/sistema-{modo}-{rep + 1}.json"
            ferramenta("scripts/gerador_carga.py", "--alvo", alvo, "--n", str(a.n), "--clientes",
                       str(a.clientes), "--saida", saida)
            rodadas.append(saida)
    sh("docker", "compose", "--profile", "referencia", "stop", "single")


# ------------------------------------------------------------------ relatório
def _med(v):
    return statistics.median(v) if v else float("nan")


def relatorio(_a=None):
    linhas = ["# Resultados do benchmark", "",
              "Gerado por `python scripts/benchmark.py relatorio` a partir dos JSON desta pasta. "
              "Metodologia e interpretação: [doc 09](../09-paralelismo-e-desempenho.md).", ""]
    p = os.path.join(BENCH, "paralelo.json")
    if os.path.exists(p):
        d = json.load(open(p, encoding="utf-8"))
        amb, c = d["ambiente"], d["carga"]
        linhas += ["## 1. Recálculo isolado: sequencial x processos", "",
                   f"{c['pedidos']} pedidos, {c['janelas']} janelas de trânsito, {c['repeticoes']} repetições por "
                   f"configuração. Python {amb['python']}, {amb['cpus_logicas']} CPUs lógicas, "
                   f"{'dentro do container' if amb['em_container'] else 'no host'} ({amb['sistema']}).", "",
                   "| configuração | mediana (s) | mín–máx (s) | desvio (s) | speedup | eficiência | Karp-Flatt |",
                   "|---|---:|---:|---:|---:|---:|---:|"]
        for r in d["resultados"]:
            kf = f"{r['karp_flatt']:.3f}" if r["karp_flatt"] is not None else "—"
            linhas.append(f"| {r['config']} | {r['mediana_s']:.2f} | {r['min_s']:.2f}–{r['max_s']:.2f} | "
                          f"{r['desvio_s']:.2f} | {r['speedup']:.2f}x | {r['eficiencia']:.0%} | {kf} |")
        linhas.append("")
    p = os.path.join(BENCH, "recalculo.json")
    if os.path.exists(p):
        d = json.load(open(p, encoding="utf-8"))
        linhas += ["## 2. Recálculo dentro do serviço de pedidos", "",
                   f"{d['pedidos']} pedidos em aberto, trânsito com {d.get('janelas', '?')} janelas; cada medição é um "
                   "recálculo forçado de todos os pedidos (mesmo trabalho), alternando a ordem 1/8 processos. "
                   f"Mediana de {d['repeticoes']} repetições.", "",
                   "| processos | coleta (ms) | cálculo (ms) | aplicação + SQLite (ms) | total (ms) | speedup total | speedup do cálculo |",
                   "|---:|---:|---:|---:|---:|---:|---:|"]
        por_p = {}
        for m in d["medicoes"]:
            por_p.setdefault(m["processos"], []).append(m)
        base = por_p.get(1)
        for proc, ms in sorted(por_p.items()):
            col, calc, apl, tot = (_med([m[k] for m in ms]) for k in ("ms_coleta", "ms_calculo", "ms_aplicacao", "ms_total"))
            s_tot = _med([m["ms_total"] for m in base]) / tot if base else float("nan")
            s_calc = _med([m["ms_calculo"] for m in base]) / calc if base else float("nan")
            linhas.append(f"| {proc} | {col:.0f} | {calc:.0f} | {apl:.0f} | {tot:.0f} | {s_tot:.2f}x | {s_calc:.2f}x |")
        linhas.append("")
    arqs = sorted(f for f in os.listdir(BENCH) if f.startswith("sistema-")) if os.path.isdir(BENCH) else []
    if arqs:
        por_modo = {}
        for f in arqs:
            d = json.load(open(os.path.join(BENCH, f), encoding="utf-8"))
            por_modo.setdefault(d["modo"], []).append(d)
        n = next(iter(por_modo.values()))[0]["n"]
        linhas += ["## 3. Sistema: single-node x distribuído", "",
                   f"{n} notificações distintas por rodada, {next(iter(por_modo.values()))[0]['clientes']} clientes "
                   "simultâneos dentro da rede Docker, estado zerado a cada rodada. Mediana das rodadas "
                   "(entre parênteses: mínimo–máximo).", "",
                   "| modo | rodadas | aceite (notif/s) | p50 aceite (ms) | p99 aceite (ms) | fim a fim (pedidos/s) | atraso do processamento (s) | maior fila |",
                   "|---|---:|---:|---:|---:|---:|---:|---|"]
        for modo, ds in por_modo.items():
            def faixa(fn, fmt="{:.0f}"):
                v = [fn(d) for d in ds]
                return f"{fmt.format(_med(v))} ({fmt.format(min(v))}–{fmt.format(max(v))})"
            maior = {}
            for d in ds:
                for k, v in d["profundidade_maxima"].items():
                    maior[k] = max(maior.get(k, 0), v)
            fila = ", ".join(f"{k}={v}" for k, v in sorted(maior.items(), key=lambda x: -x[1])[:2])
            linhas.append(f"| {modo} | {len(ds)} | {faixa(lambda d: d['aceite']['vazao_por_s'])} | "
                          f"{faixa(lambda d: d['aceite']['latencia_ms']['p50'], '{:.1f}')} | "
                          f"{faixa(lambda d: d['aceite']['latencia_ms']['p99'], '{:.1f}')} | "
                          f"{faixa(lambda d: d['fim_a_fim']['vazao_por_s'])} | "
                          f"{faixa(lambda d: d['atraso_do_processamento_s'], '{:.1f}')} | {fila} |")
        etapas = [d.get("etapas") for d in por_modo.get("distribuido", []) if d.get("etapas")]
        if etapas:
            linhas += ["", "Tempo médio por etapa no distribuído (mediana das rodadas):", "",
                       "| etapa | ms por mensagem |", "|---|---:|"]
            for nome in etapas[0]:
                linhas.append(f"| {nome} | {_med([e[nome]['media_ms'] for e in etapas if nome in e]):.2f} |")
        linhas.append("")
    os.makedirs(BENCH, exist_ok=True)
    with open(os.path.join(BENCH, "RESULTADOS.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(linhas))
    print("\n".join(linhas))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("etapa", choices=["paralelo", "recalculo", "sistema", "relatorio", "tudo"])
    ap.add_argument("--repeticoes", type=int, default=5, help="paralelo e recálculo")
    ap.add_argument("--repeticoes-sistema", type=int, default=3)
    ap.add_argument("--pedidos-paralelo", type=int, default=12000)
    ap.add_argument("--pedidos-recalculo", type=int, default=10000)
    ap.add_argument("--n", type=int, default=5000, help="notificações por rodada do benchmark de sistema")
    ap.add_argument("--clientes", type=int, default=32)
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    sh("docker", "compose", "build")
    etapas = {"paralelo": [bench_paralelo], "recalculo": [bench_recalculo], "sistema": [bench_sistema],
              "relatorio": [], "tudo": [bench_paralelo, bench_recalculo, bench_sistema]}[a.etapa]
    for e in etapas:
        print(f"\n=== {e.__name__} ===", flush=True)
        e(a)
    relatorio()


if __name__ == "__main__":
    main()
