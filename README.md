# rota — Núcleo de Despacho de Pedidos

[![CI](https://github.com/gabrielfranca10/rota-fccpd/actions/workflows/ci.yml/badge.svg)](https://github.com/gabrielfranca10/rota-fccpd/actions/workflows/ci.yml)

**Disciplina:** CCA — Fundamentos de Computação Concorrente, Paralela e Distribuída — CESAR School, 2026.2
**Professor:** Jorge Soares de Farias Júnior
**Equipe:** Gabriel França · Caio Leimig · Fernando Soares · Ramsés Cordeiro

O **rota** é o núcleo de despacho de pedidos de uma central de delivery multi-plataforma:
receber notificações de pedido em rajada, deduplicá-las, calcular a **hora limite de entrega**
(preparo, distância, pico de trânsito, bloqueio de via, entrega expressa), despachar automaticamente
para o entregador disponível de menor carga sem nunca estourar sua capacidade, manter uma fila de
espera para quando a frota está cheia, monitorar pedidos em risco e recalcular tudo quando o
trânsito muda — sem nunca duplicar, perder ou calcular errado um pedido, mesmo com dezenas de
threads ao mesmo tempo.

| Entrega | O que tem | Como rodar |
|---|---|---|
| **2 — distribuída (final)** | nginx + 2 gateways, serviço de **pedidos** e de **frota** (cada um com SQLite), **cluster RabbitMQ de 3 nós**, recálculo em vários processos, tudo em containers | `docker compose up -d --build --wait` |
| 1 — single-node | o mesmo domínio num processo, com concorrência local (threads e locks) | `python -m rota` |

## Entrega 2: como executar

Requisitos: Docker com Compose v2 e Python 3.10+ (só para os scripts, que usam apenas a biblioteca padrão).

```bash
cp .env.example .env                    # troque senhas e tokens; ROTA_PORTA_HOST se a 8080 estiver ocupada
docker compose up -d --build --wait     # 9 containers
# http://localhost:8080   dashboard (quadro "Serviços" mostra cada nó e as filas) e API
# http://localhost:15672  RabbitMQ (nó 1; 15673 e 15674 = nós 2 e 3)

python scripts/demo_distribuida.py      # mensageria: fluxo ponta a ponta, duplicata, consumidor parado, broker reiniciado
python scripts/demo_consistencia.py     # item 5: atualizações simultâneas pelos 2 gateways
python scripts/demo_falhas.py           # item 6: derruba gateway, pedidos, frota e o nó líder do broker, com carga
python scripts/benchmark.py tudo        # itens 3 e 4 (~25 min); resultados em docs/bench/
python scripts/carga.py                 # 5 000 requisições + auditoria cruzada Pedidos x Frota
python -m unittest discover -s tests -t .   # 69 testes, sem Docker
docker compose down -v                  # derruba tudo e apaga os volumes
```

A ordem das demos importa: a de consistência precisa da frota com vagas livres, e a de falhas e a carga
a enchem de pedidos. Para repetir do zero: `docker compose down -v && docker compose up -d --wait`.

## Entrega 2: relatório

```mermaid
flowchart LR
    cli["plataformas / app / dashboard"] -- HTTP --> lb["nginx"]
    lb --> g1["gateway-1"] & g2["gateway-2"]
    subgraph mq["RabbitMQ: 3 nós, filas quorum replicadas"]
        q1[["pedidos.notificacoes"]]
        q2[["frota.pedidos"]]
        q3[["pedidos.frota"]]
    end
    g1 & g2 -- notificacao.recebida --> q1
    q1 --> ped["pedidos + pool de processos"]
    ped -- pedido.criado / recalculado --> q2
    q2 --> fro["frota"]
    fro -- pedido.atribuido --> q3
    q3 --> ped
    ped --- dbp[("SQLite")]
    fro --- dbf[("SQLite")]
    g1 & g2 -. HTTP .-> ped & fro
    ped -. "HTTP: liberar vaga" .-> fro
```

| Pedido do enunciado | Resposta curta | Detalhe |
|---|---|---|
| **1. Arquitetura distribuída** | 9 containers. **gateway** (sem estado, 2 réplicas): borda que aceita o webhook e publica. **pedidos**: dono das notificações, prazos e alertas (o núcleo da Entrega 1). **frota**: dona da capacidade dos entregadores, um recurso **global** que não pode ser dividido por restaurante. Separamos só onde há dono de dado, escala ou falha diferentes; trânsito, alertas e monitor ficaram em pedidos | [doc 07](docs/07-arquitetura-distribuida.md) |
| **2. Mensageria** | RabbitMQ com filas quorum duráveis, publisher confirms (202 só depois de gravado), ack manual depois de gravar o estado, prefetch, fila de mortas após 5 falhas, consumidores idempotentes (impressão digital e versão) e reconexão automática | [doc 07, 7.6](docs/07-arquitetura-distribuida.md#76-mensageria-como-garantimos-que-nenhuma-mensagem-se-perde) |
| **3. Paralelismo** | o recálculo das horas limite quando o trânsito muda roda num **pool de processos** (`rota/paralelo.py`, chamado em `pedidos._recalcular_todos`): **15,0 s → 2,95 s com 8 processos (5,1x)**, com resultado idêntico ao sequencial; para de crescer depois dos 8 núcleos físicos | [doc 09](docs/09-paralelismo-e-desempenho.md) |
| **4. Benchmark** | 3 medições com metodologia (ambiente, volume, repetições, ameaças à validade): cálculo isolado, recálculo no serviço (fases e lei de Amdahl) e sistema single-node x distribuído, com o gargalo identificado | [doc 09](docs/09-paralelismo-e-desempenho.md), [resultados](docs/bench/RESULTADOS.md) |
| **5. Consistência** | **forte no dono de cada dado, eventual com versão nas cópias**; demonstrado com 40 notificações iguais ao mesmo tempo (1 pedido), 10 redespachos pela última vaga (1 vence) e um pedido disputado por redespachos e confirmações; auditoria cruzada confere Pedidos x Frota | [doc 10](docs/10-consistencia-falhas-seguranca.md) |
| **6. Tolerância a falhas** | com carga rodando, derrubamos (crash real) um gateway, pedidos, frota e o nó líder do RabbitMQ: o Docker reinicia sozinho, o estado volta do SQLite, a fila segura o que chegou, outro nó assume a liderança. Nenhuma notificação aceita se perde ou duplica; os logs ficam em `docs/evidencias/` | [doc 10](docs/10-consistencia-falhas-seguranca.md) |
| **Segurança básica** | token entre serviços, token de admin, só o balanceador exposto, containers sem root e só-leitura, limite de taxa, CSP, validação dupla | [doc 10, 10.6](docs/10-consistencia-falhas-seguranca.md#106-segurança-básica) |
| **Uso de IA** | prompts, decisões aceitas e rejeitadas, erros encontrados | [doc 08](docs/08-registro-uso-ia-entrega2.md) |

## Entrega 1: rodando o single-node em 1 minuto

Requisito: **Python 3.10+**. Não há dependências externas. (No Windows use `python` no lugar de `python3`.)

```bash
python3 -m unittest discover -s tests -t .              # 69 testes (50 da Entrega 1 + 19 da Entrega 2)
python3 -m rota --relogio-simulado 2026-09-21T11:00      # servidor em http://127.0.0.1:8080
python3 scripts/carga.py                                 # em outro terminal: carga + auditoria
```

Abra `http://127.0.0.1:8080` no navegador para ver o dashboard ao vivo. Consulta rápida via API:
`curl http://127.0.0.1:8080/api/v1/pedidos?status=EM_RISCO`

A cada push o [CI](.github/workflows/ci.yml) roda os 69 testes (Python 3.10 e 3.13), as duas demos de
concorrência, uma carga reduzida que só passa se a auditoria das invariantes voltar `ok` e, desde a
Entrega 2, sobe o `docker compose` completo e roda as demos de consistência, de mensageria e de falhas e a carga contra ele.

Para conferir que os próprios testes pegam os bugs (e não só que passam), `python3 scripts/mutacoes.py`
injeta 12 bugs de concorrência, um por vez, numa cópia do código e exige que a suíte falhe em cada um
(leva alguns minutos; ver doc 04).

## O dashboard

Painel somente leitura sobre a API, atualizado a cada 4 s: pedidos por situação, os próximos limites de
entrega, ocupação de cada entregador, avisos do sistema e a auditoria das invariantes sob demanda.

![Visão geral do dashboard](docs/img/dashboard-visao-geral.png)

Durante a rajada de 5 000 notificações do `scripts/carga.py` (4 entregadores, capacidade total 15), quase
todos os pedidos ficam aguardando entregador e os entregadores aparecem no limite. É o comportamento
esperado sob escassez de frota, não uma falha (ver doc 04).

![Dashboard sob carga](docs/img/dashboard-sob-carga.png)

Em tela estreita o menu lateral some e as colunas se reorganizam:

<img src="docs/img/dashboard-celular.png" alt="Dashboard em tela estreita" width="320">

## Documentação (mapeada à rubrica)

| Documento | Critério da rubrica |
|---|---|
| [01 — Escopo e arquitetura](docs/01-escopo-e-arquitetura.md) | Project Scope and Architecture Design |
| [02 — Concorrência e sincronização](docs/02-concorrencia-e-sincronizacao.md) | Identification of Concurrency Risks and Synchronization |
| [03 — Protocolos e dados](docs/03-protocolos-e-dados.md) | Communication Protocols and Data Handling |
| [04 — Protótipo e resultados](docs/04-prototipo-e-resultados.md) | Single-Node Prototype Execution |
| [05 — Registro de uso de IA](docs/05-registro-uso-ia.md) | Artificial Intelligence Usage and Documentation |
| [06 — Apresentação e perguntas](docs/06-apresentacao.md) | Oral Presentation and Team Collaboration |
| **Entrega 2** | |
| [07 — Arquitetura distribuída e mensageria](docs/07-arquitetura-distribuida.md) | Complete Distributed System · Asynchronous Messaging |
| [08 — Registro de uso de IA (Entrega 2)](docs/08-registro-uso-ia-entrega2.md) | Artificial Intelligence Usage and Documentation |
| [09 — Paralelismo e desempenho](docs/09-paralelismo-e-desempenho.md) | Parallel Processing with Measured Gain · Performance Evaluation |
| [10 — Consistência, falhas e segurança](docs/10-consistencia-falhas-seguranca.md) | Data Consistency · Fault Tolerance |
| [06 — Apresentação](docs/06-apresentacao.md) (seção 6.0) | Oral Presentation and Team Collaboration |

## Estrutura

```
rota/
  __main__.py     linha de comando e desligamento gracioso
  nucleo.py       núcleo concorrente: ingestão, pedidos, despacho, trânsito, monitor, auditoria
  transito.py     estado de trânsito imutável + cálculo da hora limite de entrega (função pura)
  rwlock.py       lock de leitores/escritor com preferência para o escritor
  http_api.py     servidor HTTP com pool limitado de threads + rotas REST/JSON + dashboard estático
  dominio.py      entidades, erros e validação de identificadores
  relogio.py      relógio real (horário de Brasília) e simulado
  seed.py         entregadores e restaurantes fictícios
  static/         dashboard.html/css/js (painel visual somente leitura sobre a API)
  paralelo.py     recálculo em vários processos (Entrega 2)
  distribuido/    Entrega 2: gateway, pedidos, frota, barramento (RabbitMQ), mensagens, persistência (SQLite)
scripts/          Entrega 1: demo.py, demo_corrida.py, demo_deadlock.py, carga.py, mutacoes.py
                  Entrega 2: demo_distribuida.py, demo_consistencia.py, demo_falhas.py,
                  benchmark.py, bench_paralelo.py, gerador_carga.py, grafico_bench.py
tests/            test_transito, test_nucleo, test_concorrencia, test_http, test_distribuido, test_paralelo
docs/             documentos 01 a 10; docs/bench (benchmark); docs/evidencias (logs das demos)
deploy/           nginx.conf (balanceador), rabbitmq.conf (cluster)
Dockerfile, docker-compose.yml, .env.example, requirements.txt (só o modo distribuído usa: pika)
```

> Aviso: o cálculo de trânsito do protótipo é uma simplificação didática (velocidade constante +
> fator de pico/bloqueio). Não substitui um serviço de mapas/roteirização real.
