# 9. Paralelismo com ganho medido e avaliação de desempenho

> Itens **3 (paralelismo)** e **4 (benchmark)** do enunciado. Todos os números desta página saem de
> `python scripts/benchmark.py tudo` (JSON e tabela em [`docs/bench/`](bench/RESULTADOS.md)) e podem
> ser refeitos em qualquer máquina com Docker.

## 9.1 A tarefa pesada e por que ela

Quando a central declara uma janela de pico ou bloqueio, **todo pedido em aberto** precisa ter a
hora limite recalculada (RF8). `calcular_hora_limite` simula o trajeto **minuto a minuto** e, a
cada minuto, percorre **todas** as janelas declaradas. Com milhares de pedidos e um trânsito
carregado, isso leva segundos de CPU pura, e durante esse tempo os prazos exibidos estão
desatualizados. É a tarefa mais pesada do sistema e a que mais se beneficia de paralelismo:

- é **CPU pura**: não espera rede nem disco;
- é **embaraçosamente paralela**: cada pedido é independente;
- a função é **pura** desde a Entrega 1 (mesma entrada → mesma saída, não toca estado
  compartilhado) e o `Transito` é **imutável**, então não há o que sincronizar durante o cálculo.

A ingestão, ao contrário, é dominada por espera (broker, disco, rede). Já está "paralela" do
jeito certo para I/O, com vários consumidores e threads, e é medida no 9.5.

## 9.2 Onde está o trecho paralelo

| O quê | Onde |
|---|---|
| Pool de processos, divisão em lotes, limiar | [`rota/paralelo.py`](../rota/paralelo.py) (`CalculadoraParalela`) |
| As 3 fases do recálculo no serviço | [`rota/distribuido/pedidos.py`](../rota/distribuido/pedidos.py) (`_recalcular_todos`) |
| Prova de que o paralelo dá o mesmo resultado | `tests/test_paralelo.py`; o benchmark confere de novo a cada configuração; a auditoria (oráculo sequencial) confere no sistema rodando |

```
recálculo (thread "recalculo" do serviço de pedidos), tudo sob a LEITURA do trânsito (L1):
  1. coleta     restaurante a restaurante, sob o lock de cada um (L2), copia as entradas
                (imutáveis) dos pedidos em aberto                                  ── sequencial
  2. cálculo    SEM nenhum lock: os pedidos vão em lotes para N processos
                (ProcessPoolExecutor, contexto forkserver)                          ── PARALELO
  3. aplicação  de novo sob o L2 de cada restaurante: grava resultado na memória e
                no SQLite (um commit por restaurante); alertas depois do commit    ── sequencial
```

**Por que processos e não threads.** No CPython, o GIL deixa só uma thread por vez executar
bytecode Python. Threads funcionam muito bem para sobrepor **espera**, que é o caso de toda a
Entrega 1 e da ingestão. Para CPU pura, 8 threads levariam o mesmo tempo que 1. Cada processo tem o
seu interpretador e o seu GIL, então o cálculo roda de fato em vários núcleos. O custo é que os
dados vão por cópia (pickle) para o filho e o resultado volta por cópia.

**Por que `forkserver` e não `fork`.** O serviço tem várias threads com locks em uso (pika,
servidor HTTP, núcleo). `fork` copiaria um lock que outra thread estava segurando, e no filho ele
ficaria travado para sempre. O `forkserver` cria os filhos a partir de um processo limpo.

**Detalhes que importam:** lotes de `pedidos / (processos × 4)`, para que um processo que termina
cedo pegue outro lote; abaixo de **200 pedidos** roda sequencial, porque mandar o lote a outro
processo custaria mais do que calcular; o pool é **aquecido na subida** do serviço (cerca de
1 s), não no primeiro recálculo.

## 9.3 Metodologia

| | |
|---|---|
| **Ambiente** | notebook AMD Ryzen 7 5700U (**8 núcleos físicos / 16 threads**, 1,8 GHz base, turbo até 4,3 GHz), 13,8 GB de RAM, Windows 11 + Docker Desktop (WSL2) com 16 CPUs e 6,7 GB para os containers; Python 3.13 na imagem `python:3.13-slim` |
| **Onde roda** | tudo **dentro dos containers**, inclusive os clientes de carga (serviço `ferramentas`, na mesma rede Docker), para não medir o encaminhamento de portas do Docker Desktop nem o `TIME_WAIT` do Windows |
| **Ferramentas** | `scripts/bench_paralelo.py` (9.4), `scripts/benchmark.py recalculo` (9.5), `scripts/gerador_carga.py` via `scripts/benchmark.py sistema` (9.6); relatório: `scripts/benchmark.py relatorio`; gráficos: `scripts/grafico_bench.py` |
| **Repetições** | 5 por configuração no paralelismo e no recálculo; 3 rodadas (com o sistema **zerado** a cada uma: `down -v` / `up`) no benchmark de sistema. Reportamos **mediana**, mínimo–máximo e desvio padrão |
| **Correção** | toda configuração paralela é comparada com o resultado sequencial e precisa ser **idêntica**; todo teste de sistema termina com o sistema parado e todos os pedidos criados |
| **Carga** | sintética e **determinística** (semente fixa): os mesmos pedidos e janelas em toda execução |

**Ameaças à validade (o que pode distorcer):**
- É um **notebook**: com 1 núcleo ativo o turbo sobe mais do que com 8 ativos, e aquecendo o clock
  cai. Isso **subestima** o speedup e explica parte da variância. Mitigamos com repetições,
  mediana e ordem alternada no 9.5.
- O Docker Desktop roda numa VM: os números absolutos não valem para um servidor Linux. As
  **razões** (speedup, onde está o gargalo) são o que importa.
- Os 3 nós do RabbitMQ, pedidos, frota, gateways e o gerador de carga dividem a **mesma CPU**. No
  9.6 isso é parte do resultado: a replicação do broker disputa CPU com o resto.

## 9.4 Resultado 1: o cálculo isolado, sequencial x processos

12 000 pedidos, 24 janelas de trânsito (590 KB serializados por recálculo), 5 repetições.

| configuração | mediana (s) | mín–máx (s) | desvio (s) | speedup | eficiência | Karp-Flatt |
|---|---:|---:|---:|---:|---:|---:|
| sequencial (sem pool) | 15,02 | 14,43–16,13 | 0,78 | 1,00x | 100% | — |
| pool com 1 processo | 15,80 | 15,15–16,60 | 0,52 | 0,95x | 95% | — |
| pool com 2 processos | 8,31 | 7,51–8,63 | 0,44 | 1,81x | 90% | 0,107 |
| pool com 4 processos | 4,44 | 4,17–4,75 | 0,22 | 3,39x | 85% | 0,060 |
| pool com 6 processos | 3,89 | 3,54–5,37 | 0,76 | 3,87x | 64% | 0,110 |
| pool com 8 processos | 2,95 | 2,56–3,21 | 0,25 | **5,10x** | 64% | 0,081 |
| pool com 12 processos | 2,43 | 2,29–3,04 | 0,32 | 6,19x | 52% | 0,085 |
| pool com 16 processos | 2,36 | 1,94–2,51 | 0,24 | **6,38x** | 40% | 0,101 |

![Speedup do recálculo em função do número de processos: sobe quase em linha até 4, chega a 5,1x com 8 e se achata em 6,4x com 16, contra o ideal de 16x](bench/speedup.svg)

**Interpretação:**
- **Ganhou, e muito:** de 15,0 s para 2,95 s com 8 processos (**5,1x**). Com 16, **2,36 s (6,4x)**.
- **O custo de ir para outro processo é pequeno, mas existe:** o pool com **1** processo é 5% mais
  lento que o sequencial (0,95x). É o preço de serializar 590 KB e trazer os resultados de volta,
  sem nenhum paralelismo para compensar.
- **Até 4 processos a eficiência fica em 85–90%**: os núcleos estão livres e o trabalho se divide bem.
- **Onde parou de crescer: depois dos 8 núcleos físicos.** De 8 para 16 processos o ganho é só
  de 5,1x para 6,4x. Os processos 9 a 16 rodam nos "irmãos" SMT dos mesmos núcleos, que dividem
  unidades de execução e cache: rendem uns 25% a mais, não o dobro.
- **Por que nem com 8 chega a 8x:** a métrica de Karp-Flatt (fração serial estimada) fica quase
  constante, entre 0,06 e 0,11, em todas as configurações. Se a sobrecarga crescesse com o número
  de processos (contenção, IPC), ela subiria. Ela **não** sobe. O que limita é um custo fixo
  (serializar, distribuir, juntar) e, principalmente, a **frequência**: com 1 núcleo ativo o
  Ryzen fica em turbo alto, e com 8 núcleos ativos cada um roda mais devagar. O sequencial é
  medido no melhor caso de clock.
- O ponto de 6 processos tem o maior desvio (máximo de 5,37 s, uma repetição lenta). É o efeito
  térmico do notebook, por isso usamos a mediana.

**Decisão tirada daqui:** o serviço usa **8 processos** por padrão (`ROTA_PROCESSOS_RECALCULO`).
Passar disso rende pouco e disputa CPU com os consumidores e com o broker, que rodam na mesma
máquina.

## 9.5 Resultado 2: o recálculo dentro do serviço (com locks e SQLite)

O número do 9.4 mede só o cálculo. No serviço de verdade, o recálculo também precisa **coletar**
as entradas (sob os locks) e **aplicar** os resultados (memória + SQLite). Medimos isso no sistema
rodando, com 10 000 pedidos em aberto e o trânsito com 12 janelas. Cada medição é um **recálculo
forçado de todos os pedidos** (`POST /api/v1/admin/recalculo`), então o trabalho é idêntico em
toda medição. O número de processos é trocado em tempo de execução, e a ordem alterna (1→8, 8→1,
…) para que o aquecimento do notebook não favoreça nenhum dos lados. 5 repetições, mediana.

| processos | coleta (ms) | cálculo (ms) | aplicação + SQLite (ms) | total (ms) |
|---:|---:|---:|---:|---:|
| 1 | 53 | 8 918 | 3 276 | **12 235** |
| 8 | 48 | 1 645 | 3 502 | **5 153** |
| ganho | — | **5,4x** | — | **2,4x** |

![Barras empilhadas: com 1 processo o cálculo domina (8,9 s de 12,2 s); com 8 processos o cálculo cai para 1,6 s e a gravação no SQLite (3,5 s) vira a maior fatia](bench/fases-recalculo.svg)

**Interpretação: a lei de Amdahl, ao vivo.**
- A parte paralela (cálculo) ficou **5,4x mais rápida**, em linha com o 9.4.
- O **total** ganhou só **2,4x**, porque coleta e aplicação são sequenciais e não mudaram (cerca de
  3,3 s). Com 1 processo elas já eram 27% do tempo. Pela lei de Amdahl, com 27% serial o máximo
  possível, **com infinitos processos**, seria 1 / 0,27 ≈ **3,7x**.
- **Com 8 processos, o gargalo do recálculo deixa de ser a CPU e passa a ser a gravação em disco:**
  3,5 s dos 5,2 s são serializar 10 000 pedidos em JSON e gravá-los no SQLite, um restaurante
  por vez, segurando o lock dele. Mais processos não mudariam nada; melhoraria (a) gravar menos,
  (b) gravar em lote maior ou (c) paralelizar a aplicação entre restaurantes, que já têm locks
  independentes.
- Aplicamos a (a) no recálculo normal (doc 08, E34): quando uma janela é declarada, só vão ao
  disco os pedidos cujo prazo **mudou**. O forçado medido aqui grava todos, ou seja, é o **pior
  caso**.
- Variância: as repetições 4 e 5 com 1 processo foram ~50% mais lentas que as primeiras (17,8 s e
  18,6 s), e a última com 8 também (8,0 s). É o notebook esquentando depois de vários minutos a
  100%. A ordem alternada e a mediana impedem que isso favoreça um dos lados.

## 9.6 Resultado 3: o sistema, single-node x distribuído

**O que foi medido:** 5 000 notificações **distintas** (trabalho útil, sem duplicatas), mandadas
por 32 clientes simultâneos de dentro da rede Docker. Três rodadas por modo, cada uma com o sistema
**zerado** (`down -v` / `up`). Comparamos a Entrega 1 (`single`: um processo com threads, na mesma
imagem e na mesma VM) com o sistema distribuído completo (nginx, 2 gateways, cluster RabbitMQ de 3
nós, pedidos e frota com SQLite). Métricas: **aceite** (quanto tempo a plataforma espera pelo 202, e
quantas notificações por segundo o sistema aceita), **fim a fim** (do primeiro envio até todos os
pedidos criados e o sistema parado) e a **profundidade das filas**, amostrada a cada 100 ms.

| modo | aceite (notif/s) | p50 / p99 do aceite (ms) | respostas 503 (reenviadas) | fim a fim (pedidos/s) | atraso do processamento após o último 202 | maior fila |
|---|---:|---:|---:|---:|---:|---|
| single-node (Entrega 1) | 188 (154–190) | 92 / 253 | 2 375 a 3 429 por rodada | **188** (153–188) | 0,2 s | fila interna = 1 000 (cheia) |
| distribuído | **292** (289–306) | 98 / 257 | **0** | 81 (77–83) | 44,6 s | `pedidos.notificacoes` = 3 305; `frota.pedidos` = 1 295 |

Mediana das 3 rodadas (entre parênteses: mínimo–máximo). Tempo médio por mensagem em cada etapa do
distribuído, lido das métricas dos próprios serviços:

| etapa | ms por mensagem | consumidores | teto teórico |
|---|---:|---:|---:|
| gateway: publicar no broker e esperar a confirmação (2 de 3 nós gravaram) | 41,9 | 32 threads × 2 réplicas | — |
| pedidos: tratar uma notificação (validar, calcular, gravar no SQLite, publicar `pedido.criado` com confirmação) | 36,1 | 4 | ≈ 111/s |
| frota: tratar `pedido.criado` (decidir, gravar, publicar `pedido.atribuido` com confirmação) | 23,1 | 2 | ≈ 87/s |
| pedidos: aplicar `pedido.atribuido` | 5,4 | 2 | — |

**Interpretação:**
- **O distribuído aceita 55% mais rápido e não recusa nada.** O gateway só valida e publica. A
  plataforma recebe o 202 sem esperar o processamento, e o broker absorve a rajada (a fila de
  notificações chegou a 3 305). O single-node aceita só na velocidade em que processa: a fila
  interna de 1 000 enche, ele devolve 503 (backpressure, como na Entrega 1) e a plataforma
  precisa reenviar 2 a 3 mil vezes.
- **Mas, fim a fim, o distribuído é 2,3x mais lento** (81 contra 188 pedidos/s). Cada pedido agora
  passa por duas publicações com confirmação de **gravação replicada** (a notificação e o
  `pedido.criado`), dois commits no SQLite e mais rede. O single-node faz tudo em memória.
- **É a troca que escolhemos.** Em troca dessa vazão, o distribuído não perde nada se qualquer
  processo morrer (doc 10), sobrevive à queda de um nó do broker, e a ingestão nunca recusa uma
  rajada. O single-node perde tudo o que está na memória se cair.

## 9.7 Onde está o gargalo

1. **No sistema: o processamento das filas, e dentro dele a confirmação replicada do broker.** A fila
   que cresce é `pedidos.notificacoes` (3 305): o consumidor de pedidos é a etapa mais lenta.
   Ele leva 36 ms por notificação, e quase todo esse tempo é **espera**: commit no SQLite e
   publicar `pedido.criado` esperando 2 dos 3 nós do RabbitMQ gravarem. O próprio gateway leva
   42 ms só para publicar. Durante a carga, **cada nó do RabbitMQ usou 3 a 3,6 CPUs** (o Raft das
   filas quorum, com `fsync`), na mesma máquina que todo o resto. Com 4 consumidores, o teto é
   cerca de 111/s; a frota, com 2 consumidores a 23 ms, fica em cerca de 87/s, logo atrás (a fila
   dela chegou a 1 295). O medido, 81/s fim a fim, é o mais lento dos dois.
2. **No recálculo: depois do paralelismo, a gravação.** Com 8 processos o cálculo foi de 8,9 s para
   1,6 s, e a aplicação no SQLite (3,5 s, sequencial) virou 2/3 do tempo (9.5).
3. **No cálculo isolado: os núcleos físicos.** O speedup se achata depois de 8 processos (9.4).

**O que faríamos para escalar, em ordem de custo/benefício:**
- mais consumidores na frota (de 2 para 4) e em pedidos: as etapas esperam I/O, então threads ajudam;
- publicar o `pedido.criado` de forma assíncrona (confirmações em lote, em vez de esperar cada uma);
- particionar o serviço de pedidos por restaurante (a fronteira já existe, doc 07, 7.3) e rodar
  várias instâncias, cada uma com a sua fila;
- num ambiente real, o broker em máquinas separadas: aqui os 3 nós disputam a mesma CPU e o mesmo
  disco com os serviços que eles atendem.
