"""Gera os gráficos do doc 09 a partir dos JSON do benchmark (só biblioteca padrão, SVG puro).

    python scripts/grafico_bench.py      # docs/bench/speedup.svg e docs/bench/fases-recalculo.svg

Os mesmos números estão em tabela em docs/bench/RESULTADOS.md (a tabela é a "visão acessível"
do gráfico). Cores: paleta categórica de referência (azul, laranja, verde-água), com modo escuro.
"""
import json
import os
import statistics

BENCH = os.path.join(os.path.dirname(__file__), "..", "docs", "bench")

ESTILO = """<style>
  .raiz { --sup:#ffffff; --t1:#191919; --t2:#666666; --grade:#e6e6e6; --eixo:#bdbdbd;
          --s1:#257de0; --s2:#f47230; --s3:#00b894; --ref:#9a9a9a; }
  @media (prefers-color-scheme: dark) {
    .raiz { --sup:#191919; --t1:#efefef; --t2:#9c9c9c; --grade:#2e2e2e; --eixo:#4a4a4a;
            --s1:#338ced; --s2:#e76624; --s3:#00a888; --ref:#7a7a7a; } }
  text { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; fill: var(--t1); }
  .sec { fill: var(--t2); font-size: 12px; } .tit { font-size: 15px; font-weight: 600; }
  .grade { stroke: var(--grade); stroke-width: 1; } .eixo { stroke: var(--eixo); stroke-width: 1; }
</style>"""


def svg(largura, altura, corpo, titulo):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {largura} {altura}" width="{largura}" '
            f'height="{altura}" role="img" aria-label="{titulo}"><title>{titulo}</title>{ESTILO}'
            f'<g class="raiz"><rect width="{largura}" height="{altura}" fill="var(--sup)"/>{corpo}</g></svg>')


def grafico_speedup():
    d = json.load(open(os.path.join(BENCH, "paralelo.json"), encoding="utf-8"))
    pontos = [(r["processos"], r["speedup"]) for r in d["resultados"][1:]]
    nucleos_fisicos = 8
    L, A, m = 720, 420, {"e": 56, "d": 150, "t": 56, "b": 52}
    xmax, ymax = 16, 16
    X = lambda p: m["e"] + (p / xmax) * (L - m["e"] - m["d"])          # noqa: E731
    Y = lambda s: A - m["b"] - (s / ymax) * (A - m["t"] - m["b"])      # noqa: E731
    c = [f'<text class="tit" x="{m["e"]}" y="24">Recálculo: speedup x processos</text>',
         f'<text class="sec" x="{m["e"]}" y="42">{d["carga"]["pedidos"]} pedidos, {d["carga"]["janelas"]} janelas; '
         f'mediana de {d["carga"]["repeticoes"]} repetições; {d["ambiente"]["cpus_logicas"]} CPUs lógicas</text>']
    for v in range(0, ymax + 1, 4):
        c.append(f'<line class="grade" x1="{X(0)}" x2="{X(xmax)}" y1="{Y(v)}" y2="{Y(v)}"/>'
                 f'<text class="sec" x="{X(0) - 8}" y="{Y(v) + 4}" text-anchor="end">{v}x</text>')
    for p in (1, 2, 4, 6, 8, 12, 16):
        c.append(f'<text class="sec" x="{X(p)}" y="{A - m["b"] + 18}" text-anchor="middle">{p}</text>')
    c.append(f'<line class="eixo" x1="{X(0)}" x2="{X(xmax)}" y1="{Y(0)}" y2="{Y(0)}"/>')
    c.append(f'<text class="sec" x="{(X(0) + X(xmax)) / 2}" y="{A - 12}" text-anchor="middle">processos</text>')
    # anotação: núcleos físicos
    c.append(f'<line x1="{X(nucleos_fisicos)}" x2="{X(nucleos_fisicos)}" y1="{Y(0)}" y2="{Y(ymax)}" '
             f'stroke="var(--eixo)" stroke-width="1" stroke-dasharray="2 4"/>'
             f'<text class="sec" x="{X(nucleos_fisicos) + 6}" y="{Y(ymax) + 12}">8 núcleos físicos</text>')
    # referência: ideal linear
    c.append(f'<line x1="{X(1)}" y1="{Y(1)}" x2="{X(xmax)}" y2="{Y(xmax)}" stroke="var(--ref)" '
             f'stroke-width="2" stroke-dasharray="6 5"/>')
    c.append(f'<text class="sec" x="{X(xmax) + 8}" y="{Y(xmax) + 4}">ideal ({xmax}x)</text>')
    # série medida
    caminho = " ".join(f"{'M' if i == 0 else 'L'}{X(p):.1f},{Y(s):.1f}" for i, (p, s) in enumerate(pontos))
    c.append(f'<path d="{caminho}" fill="none" stroke="var(--s1)" stroke-width="2" stroke-linejoin="round"/>')
    for p, s in pontos:
        c.append(f'<circle cx="{X(p):.1f}" cy="{Y(s):.1f}" r="4.5" fill="var(--s1)" stroke="var(--sup)" '
                 f'stroke-width="2"><title>{p} processo(s): {s:.2f}x</title></circle>')
    for p, s in pontos:
        if p in (8, 16):
            c.append(f'<text x="{X(p) + 8}" y="{Y(s) + 16}" font-size="12">{s:.1f}x</text>')
    p, s = pontos[-1]
    c.append(f'<text x="{X(p) + 8}" y="{Y(s) - 6}" font-size="12">medido</text>')
    # legenda
    lx, ly = L - m["d"] + 24, m["t"] + 70
    c.append(f'<line x1="{lx}" x2="{lx + 22}" y1="{ly}" y2="{ly}" stroke="var(--s1)" stroke-width="2"/>'
             f'<circle cx="{lx + 11}" cy="{ly}" r="4" fill="var(--s1)"/>'
             f'<text class="sec" x="{lx + 30}" y="{ly + 4}">medido</text>'
             f'<line x1="{lx}" x2="{lx + 22}" y1="{ly + 22}" y2="{ly + 22}" stroke="var(--ref)" stroke-width="2" '
             f'stroke-dasharray="6 5"/><text class="sec" x="{lx + 30}" y="{ly + 26}">ideal linear</text>')
    with open(os.path.join(BENCH, "speedup.svg"), "w", encoding="utf-8", newline="\n") as f:
        f.write(svg(L, A, "".join(c), "Speedup do recálculo em função do número de processos"))


def grafico_fases():
    arq = os.path.join(BENCH, "recalculo.json")
    if not os.path.exists(arq):
        return
    d = json.load(open(arq, encoding="utf-8"))
    por_p = {}
    for med in d["medicoes"]:
        por_p.setdefault(med["processos"], []).append(med)
    fases = [("ms_coleta", "coleta (sob locks)", "var(--s2)"), ("ms_calculo", "cálculo", "var(--s1)"),
             ("ms_aplicacao", "aplicação + SQLite", "var(--s3)")]
    linhas = [(p, [statistics.median([x[k] for x in ms]) for k, _, _ in fases]) for p, ms in sorted(por_p.items())]
    total_max = max(sum(v) for _, v in linhas)
    L, A, m = 720, 250, {"e": 150, "d": 90, "t": 72, "b": 40}
    W = L - m["e"] - m["d"]
    altura_barra, passo = 34, 64
    X = lambda ms: m["e"] + ms / total_max * W                         # noqa: E731
    c = [f'<text class="tit" x="24" y="24">Recálculo dentro do serviço: onde o tempo vai</text>',
         f'<text class="sec" x="24" y="42">{d["pedidos"]} pedidos em aberto, trânsito com {d.get("janelas", "?")} janelas; '
         f'recálculo forçado de todos, mediana de {d["repeticoes"]} repetições (a coleta é a fatia fina à esquerda)</text>']
    lx = 24
    for i, (_, nome, cor) in enumerate(fases):
        c.append(f'<rect x="{lx}" y="52" width="12" height="12" rx="2" fill="{cor}"/>'
                 f'<text class="sec" x="{lx + 18}" y="62">{nome}</text>')
        lx += 40 + len(nome) * 6.5
    for i, (p, valores) in enumerate(linhas):
        y = m["t"] + 16 + i * passo
        c.append(f'<text x="{m["e"] - 12}" y="{y + altura_barra / 2 + 5}" text-anchor="end" font-size="13">'
                 f'{p} processo{"s" if p > 1 else ""}</text>')
        x0 = m["e"]
        for (k, nome, cor), v in zip(fases, valores):
            w = max(0.0, X(v) - m["e"] - 2)                              # 2 px de respiro entre segmentos
            c.append(f'<rect x="{x0:.1f}" y="{y}" width="{w:.1f}" height="{altura_barra}" rx="2" fill="{cor}">'
                     f'<title>{p} processo(s) · {nome}: {v:.0f} ms</title></rect>')
            x0 += w + 2
        c.append(f'<text x="{x0 + 6:.1f}" y="{y + altura_barra / 2 + 5}" font-size="13">{sum(valores):,.0f} ms'
                 .replace(",", ".") + "</text>")
    with open(os.path.join(BENCH, "fases-recalculo.svg"), "w", encoding="utf-8", newline="\n") as f:
        f.write(svg(L, A, "".join(c), "Tempo de cada fase do recálculo no serviço, 1 contra 8 processos"))


if __name__ == "__main__":
    grafico_speedup()
    grafico_fases()
    print("gráficos gerados em docs/bench/")
