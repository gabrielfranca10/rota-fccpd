# Resultados do benchmark

Gerado por `python scripts/benchmark.py relatorio` a partir dos JSON desta pasta. Metodologia e interpretação: [doc 09](../09-paralelismo-e-desempenho.md).

## 1. Recálculo isolado: sequencial x processos

12000 pedidos, 24 janelas de trânsito, 5 repetições por configuração. Python 3.13.18, 16 CPUs lógicas, dentro do container (Linux-5.15.167.4-microsoft-standard-WSL2-x86_64-with-glibc2.41).

| configuração | mediana (s) | mín–máx (s) | desvio (s) | speedup | eficiência | Karp-Flatt |
|---|---:|---:|---:|---:|---:|---:|
| sequencial (sem pool) | 15.02 | 14.43–16.13 | 0.77 | 1.00x | 100% | — |
| pool com 1 processo(s) | 15.79 | 15.15–16.59 | 0.52 | 0.95x | 95% | — |
| pool com 2 processo(s) | 8.31 | 7.50–8.62 | 0.44 | 1.81x | 90% | 0.107 |
| pool com 4 processo(s) | 4.44 | 4.17–4.75 | 0.22 | 3.39x | 85% | 0.060 |
| pool com 6 processo(s) | 3.88 | 3.54–5.37 | 0.76 | 3.87x | 64% | 0.110 |
| pool com 8 processo(s) | 2.95 | 2.56–3.21 | 0.25 | 5.10x | 64% | 0.081 |
| pool com 12 processo(s) | 2.43 | 2.29–3.04 | 0.32 | 6.19x | 52% | 0.085 |
| pool com 16 processo(s) | 2.36 | 1.94–2.51 | 0.24 | 6.38x | 40% | 0.101 |

## 2. Recálculo dentro do serviço de pedidos

10000 pedidos em aberto, trânsito com 12 janelas; cada medição é um recálculo forçado de todos os pedidos (mesmo trabalho), alternando a ordem 1/8 processos. Mediana de 5 repetições.

| processos | coleta (ms) | cálculo (ms) | aplicação + SQLite (ms) | total (ms) | speedup total | speedup do cálculo |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 53 | 8918 | 3276 | 12235 | 1.00x | 1.00x |
| 8 | 48 | 1645 | 3502 | 5153 | 2.37x | 5.42x |

## 3. Sistema: single-node x distribuído

5000 notificações distintas por rodada, 32 clientes simultâneos dentro da rede Docker, estado zerado a cada rodada. Mediana das rodadas (entre parênteses: mínimo–máximo).

| modo | rodadas | aceite (notif/s) | p50 aceite (ms) | p99 aceite (ms) | fim a fim (pedidos/s) | atraso do processamento (s) | maior fila |
|---|---:|---:|---:|---:|---:|---:|---|
| distribuido | 3 | 292 (289–306) | 98.0 (93.8–98.8) | 257.4 (255.5–283.3) | 81 (77–83) | 44.6 (44.0–48.0) | pedidos.notificacoes=3305, frota.pedidos=1295 |
| single-node | 3 | 188 (154–190) | 92.1 (91.5–98.5) | 253.0 (245.7–276.5) | 188 (153–188) | 0.2 (0.0–0.3) | fila_ingestao=1000, fila_despacho=73 |

Tempo médio por etapa no distribuído (mediana das rodadas):

| etapa | ms por mensagem |
|---|---:|
| tratar pedidos.frota (pedidos) | 5.35 |
| tratar pedidos.notificacoes (pedidos) | 36.08 |
| tratar frota.pedidos (frota) | 23.07 |
| publicar no broker (gateway) | 41.93 |
