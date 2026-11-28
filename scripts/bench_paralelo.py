"""Benchmark do item 3: recálculo das horas limite, sequencial x paralelo (processos).

    python scripts/bench_paralelo.py [--pedidos 20000] [--janelas 24] [--processos 1,2,4,8,12,16]
                                     [--repeticoes 5] [--saida docs/bench/paralelo.json]

Mede SÓ o cálculo (a parte que o paralelismo acelera), com a mesma função que o serviço usa
(`rota.paralelo`). A carga é sintética e determinística (semente fixa): mesmos pedidos e janelas
em toda execução. Para cada configuração:
  * o pool de processos é criado e AQUECIDO antes de medir (o custo de subir os processos é
    medido à parte: no serviço ele é pago uma vez, na subida);
  * roda N repetições e guarda mediana, mínimo, máximo e desvio padrão;
  * confere que o resultado é IDÊNTICO ao da versão sequencial (senão aborta).
Speedup = mediana sequencial / mediana paralela. Eficiência = speedup / processos.
Karp-Flatt (fração serial estimada) = (1/S - 1/P) / (1 - 1/P): se cresce com P, o limite não é
só a parte serial do algoritmo, é sobrecarga (pickle, IPC, núcleos físicos).
"""
import argparse
import json
import os
import pickle
import platform
import statistics
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rota.paralelo import CalculadoraParalela, calcular_lote  # noqa: E402
from tests.test_paralelo import carga  # noqa: E402  (mesma geração de carga dos testes)


def ambiente() -> dict:
    return {"python": platform.python_version(), "sistema": platform.platform(),
            "cpus_logicas": os.cpu_count(), "em_container": os.path.exists("/.dockerenv"),
            "processador": platform.processor() or platform.machine()}


def medir(funcao, repeticoes):
    tempos = []
    resultado = None
    for _ in range(repeticoes):
        t0 = time.perf_counter()
        resultado = funcao()
        tempos.append(time.perf_counter() - t0)
    return tempos, resultado


def resumo(tempos):
    return {"mediana_s": statistics.median(tempos), "min_s": min(tempos), "max_s": max(tempos),
            "desvio_s": statistics.stdev(tempos) if len(tempos) > 1 else 0.0, "amostras_s": tempos}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pedidos", type=int, default=20000)
    ap.add_argument("--janelas", type=int, default=24)
    ap.add_argument("--processos", default="1,2,4,8,12,16")
    ap.add_argument("--repeticoes", type=int, default=5)
    ap.add_argument("--saida", default="docs/bench/paralelo.json")
    a = ap.parse_args()
    lista_p = [int(x) for x in a.processos.split(",")]

    transito, itens = carga(a.pedidos, a.janelas)
    tamanho_pickle = len(pickle.dumps((transito, itens)))
    print(f"carga: {a.pedidos} pedidos, {len(transito.janelas)} janelas de trânsito, "
          f"{tamanho_pickle / 1024:.0f} KB serializados; {a.repeticoes} repetições; {ambiente()}", flush=True)

    tempos_seq, ref = medir(lambda: dict(calcular_lote(transito, itens)), a.repeticoes)
    base = statistics.median(tempos_seq)
    linhas = [{"config": "sequencial (sem pool)", "processos": 1, "aquecimento_s": 0.0, **resumo(tempos_seq),
               "speedup": 1.0, "eficiencia": 1.0, "karp_flatt": None}]
    print(f"  sequencial          mediana {base:7.3f} s", flush=True)

    for p in lista_p:
        calc = CalculadoraParalela(p, sempre_pool=True)       # com 1 processo: mede só a sobrecarga
        t0 = time.perf_counter()
        calc.aquecer()
        aquecimento = time.perf_counter() - t0
        try:
            tempos, res = medir(lambda: calc.calcular(transito, itens), a.repeticoes)
        finally:
            calc.fechar()
        if res != ref:
            sys.exit(f"ERRO: resultado com {p} processos difere do sequencial")
        med = statistics.median(tempos)
        s = base / med
        kf = ((1 / s - 1 / p) / (1 - 1 / p)) if p > 1 else None
        linhas.append({"config": f"pool com {p} processo(s)", "processos": p, "aquecimento_s": aquecimento,
                       **resumo(tempos), "speedup": s, "eficiencia": s / p, "karp_flatt": kf})
        print(f"  {p:2d} processo(s)       mediana {med:7.3f} s  speedup {s:5.2f}x  eficiência {s / p:5.0%}"
              f"  (aquecimento {aquecimento:.2f} s)", flush=True)

    os.makedirs(os.path.dirname(a.saida) or ".", exist_ok=True)
    with open(a.saida, "w", encoding="utf-8") as f:
        json.dump({"carga": {"pedidos": a.pedidos, "janelas": len(transito.janelas),
                             "bytes_serializados": tamanho_pickle, "repeticoes": a.repeticoes},
                   "ambiente": ambiente(), "resultados": linhas}, f, ensure_ascii=False, indent=2)
    print(f"resultado gravado em {a.saida} (resultados conferidos: idênticos ao sequencial)")


if __name__ == "__main__":
    main()
