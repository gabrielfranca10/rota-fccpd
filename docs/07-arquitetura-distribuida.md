# 7. Entrega 2: arquitetura distribuída e comunicação assíncrona

> **Milestone 2 (16/11).** Itens do enunciado cobertos aqui: **(1) sistema completo e arquitetura
> distribuída** e **(2) comunicação assíncrona**, mais a **orquestração** (`docker compose`) que o plano
> de ensino pede para esta etapa. O registro de uso de IA desta etapa está no [doc 08](08-registro-uso-ia-entrega2.md).
>
> **Atualizado para a entrega final (29/11):** o broker virou um **cluster de 3 nós** com filas
> replicadas, pedidos e frota **gravam o estado em disco** (SQLite) e o recálculo roda em **vários
> processos**. Os itens 3 e 4 estão no [doc 09](09-paralelismo-e-desempenho.md); os itens 5 e 6 e a
> segurança, no [doc 10](10-consistencia-falhas-seguranca.md).

## 7.1 Como rodar

Requisito: Docker com Compose v2 (Docker Desktop no Windows/macOS). Python 3.10+ só para os scripts de demonstração e carga, que rodam fora dos containers e usam apenas a biblioteca padrão.

```bash
cp .env.example .env              # troque as senhas e tokens (e a porta, se a 8080 estiver ocupada)
docker compose up -d --build --wait  # 9 containers: 3 RabbitMQ, pedidos, frota, 2 gateways, nginx

# http://localhost:8080          dashboard e API (via balanceador)
# http://localhost:15672         painel do RabbitMQ, nó 1 (15673 e 15674: nós 2 e 3)

python scripts/demo_distribuida.py   # mensageria: fluxo, duplicata, consumidor parado, broker reiniciado
python scripts/demo_consistencia.py  # item 5: conflitos simultâneos
python scripts/demo_falhas.py        # item 6: derruba gateway, pedidos, frota e um nó do broker, com carga
python scripts/benchmark.py tudo     # itens 3 e 4 (uns 15 minutos)
python scripts/carga.py              # 5 000 notificações + auditoria distribuída no fim
docker compose logs -f pedidos frota # logs (ROTA_LOG=DEBUG mostra cada mensagem)
docker compose down -v               # derruba tudo e apaga os volumes (broker e SQLite)
```

Se a porta 8080 já estiver em uso na máquina, defina `ROTA_PORTA_HOST=8088` no `.env` e use `--porta 8088` nos scripts.

O modo single-node da Entrega 1 continua existindo (`python -m rota`, ou `docker compose --profile referencia up -d single` na porta 8090). Ele é a **versão de referência** do benchmark (doc 09).

## 7.2 Diagrama

```mermaid
flowchart LR
    cli["Plataformas (webhooks)<br/>app do entregador<br/>dashboard / scripts"]
    lb["balanceador<br/>nginx · round-robin"]
    g1["gateway-1<br/>sem estado"]
    g2["gateway-2<br/>sem estado"]
    subgraph mq["RabbitMQ: cluster de 3 nós (rabbitmq-1/2/3) · filas quorum replicadas nos 3"]
        q1[["pedidos.notificacoes"]]
        q2[["frota.pedidos"]]
        q3[["pedidos.frota"]]
        dlq[["rota.mortas"]]
    end
    ped["pedidos<br/>notificações · pedidos · trânsito · alertas<br/>+ pool de processos do recálculo"]
    fro["frota<br/>entregadores · capacidade · fila de espera"]
    dbp[("SQLite<br/>volume pedidos-dados")]
    dbf[("SQLite<br/>volume frota-dados")]
    ped --- dbp
    fro --- dbf

    cli -- HTTP :8080 --> lb
    lb --> g1 & g2
    g1 & g2 -- "publica notificacao.recebida" --> q1
    q1 -- consome --> ped
    ped -- "publica pedido.criado / recalculado" --> q2
    q2 -- consome --> fro
    fro -- "publica pedido.atribuido / aguardando" --> q3
    q3 -- consome --> ped
    g1 & g2 -. "HTTP: consultas e comandos" .-> ped
    g1 & g2 -. "HTTP: entregadores, redespacho" .-> fro
    ped -. "HTTP: liberar vaga (confirmação)" .-> fro
    q1 & q2 & q3 -. "inválida ou 5 falhas" .-> dlq
```

Setas cheias são **eventos assíncronos** pelo broker. Setas pontilhadas são **chamadas HTTP síncronas**, usadas só para comandos que precisam de resposta imediata (ver 7.5).

| Nó (container) | Processo | Estado | Réplicas | Exposto fora da rede Docker |
|---|---|---|---|---|
| `balanceador` | nginx 1.27 | nenhum | 1 | porta 8080 |
| `gateway-1`, `gateway-2` | `python -m rota.distribuido gateway` | **nenhum** | 2 | não (só via balanceador) |
| `pedidos` | `python -m rota.distribuido pedidos` (+ até 8 processos filhos do recálculo) | notificações, restaurantes, pedidos, trânsito, alertas (SQLite no volume `pedidos-dados`) | 1 | não |
| `frota` | `python -m rota.distribuido frota` | entregadores, agendas, fila de espera (SQLite no volume `frota-dados`) | 1 | não |
| `rabbitmq-1`, `-2`, `-3` | RabbitMQ 4.1 + management, em cluster | filas quorum com uma réplica em cada nó (um volume por nó) | 3 | painéis 15672–15674, só em `127.0.0.1` |

Os três serviços Python usam **a mesma imagem**, mudam só o comando, rodam como usuário sem privilégio, com sistema de arquivos só-leitura (só `/dados` e `/tmp` são graváveis), e têm healthcheck (`GET /health`). Todos os containers têm `restart: unless-stopped`; os nossos têm `init: true`, então um crash do processo derruba o container e o Docker o sobe de novo sozinho (doc 10).

## 7.3 Por que cada serviço existe separado

A regra foi separar só onde existe uma **fronteira real**: dono diferente do dado, necessidade de escala diferente ou modo de falha que não deve contaminar o resto. O enunciado avisa que não é preciso transformar tudo em microsserviço, e não fizemos isso.

| Serviço | Por que é separado | O que ganha com isso |
|---|---|---|
| **gateway** | É a borda: recebe webhooks em rajada de plataformas que **não podem esperar** o processamento. Não guarda estado. | Escala horizontal trivial (2 réplicas já na demo, qualquer uma atende qualquer requisição). Se Pedidos estiver lento ou fora, o webhook continua sendo aceito, porque o gateway só precisa do broker. Validação de entrada na fronteira. |
| **pedidos** | Dono do ciclo de vida do pedido e do cálculo do prazo (a regra de negócio principal). O dado se divide naturalmente **por restaurante** (é a unidade de lock da Entrega 1). | Pode ser particionado por restaurante no futuro sem disputar recurso com outra partição, já que a frota está fora dele. |
| **frota** | A capacidade do entregador é um recurso **global**: um entregador leva pedidos de qualquer restaurante. Se ficasse dentro de Pedidos particionado, duas partições disputariam o mesmo entregador e precisaríamos de lock distribuído. | Um **único dono** da capacidade, então a regra "nunca acima da capacidade" continua sendo uma seção crítica local, sem lock distribuído. Falha isolada: com a frota fora, pedidos continuam sendo aceitos e calculados, e só a atribuição atrasa. |
| **rabbitmq** | Desacopla produtores de consumidores e guarda as mensagens enquanto o consumidor não pode recebê-las. | Ver 7.6. |
| **balanceador** | Ponto de entrada único na frente das réplicas do gateway. | Round-robin. Se uma réplica não aceita conexão, a requisição vai para a outra. |

**O que não separamos, e por quê:**
- **Trânsito** continua dentro de Pedidos. É lido em todo cálculo de prazo e muda raramente. Um serviço à parte colocaria uma chamada de rede no caminho quente sem nenhum ganho.
- **Alertas** continuam dentro de Pedidos. Quase todos nascem lá (risco, atraso, recálculo), e os que vêm da Frota chegam pelo evento que Pedidos já consome.
- **Monitor** continua dentro de Pedidos, porque o status do pedido é derivado do relógio, e o relógio (inclusive o simulado da demo) é de Pedidos.

**Mudança em relação ao plano da Entrega 1:** o doc 01 previa gRPC entre os serviços. Trocamos por **RabbitMQ para eventos + HTTP/JSON para os poucos comandos síncronos**. O enunciado desta etapa exige broker, e a maior parte da comunicação ficou assíncrona. Para os comandos que sobraram (confirmar, redespachar, consultar), o HTTP/JSON reaproveita o servidor, as rotas e o formato de erro já testados na Entrega 1, sem gerar código a partir de `.proto`.

## 7.4 Os fluxos, de ponta a ponta

Todo fluxo do sistema roda através dos serviços. Não sobrou nenhum caminho "só no diagrama":

| Fluxo (requisito da Entrega 1) | Caminho distribuído |
|---|---|
| RF1/RF2 receber notificação e deduplicar | gateway valida e publica, `pedidos.notificacoes` → pedidos deduplica pela impressão digital |
| RF3/RF4 vincular ao restaurante e calcular a hora limite | pedidos, ao consumir |
| RF5 despachar para o entregador de menor carga | pedidos publica `pedido.criado` → frota decide → `pedido.atribuido` → cópia em pedidos |
| RF6 fila de espera pelo mais urgente | frota; o recálculo chega por `pedido.recalculado` e reordena a espera |
| RF7 confirmar entrega | gateway → pedidos → frota (HTTP, libera a vaga) → pedidos registra |
| RF7 redespachar | gateway → frota (HTTP) → `pedido.atribuido` v+1 → pedidos |
| RF8 declarar trânsito e recalcular | gateway → pedidos (HTTP, devolve a versão) → recálculo assíncrono → `pedido.recalculado` para a frota |
| RF9 alertas | pedidos (os de frota chegam pelos eventos `pedido.atribuido`/`pedido.aguardando`) |
| RF10 auditoria | gateway junta a auditoria de cada serviço e compara as duas visões (7.7) |

**Ingestão até a atribuição** (o caminho quente):

```mermaid
sequenceDiagram
    autonumber
    participant P as Plataforma
    participant G as gateway-N
    participant MQ as RabbitMQ
    participant Pe as pedidos
    participant F as frota
    P->>G: POST /api/v1/notificacoes
    G->>G: valida, impressão digital, id = notif_<digital>
    G->>MQ: publish notificacao.recebida (persistente)
    MQ-->>G: confirm (gravou)
    G-->>P: 202 {notificacao_id, PENDENTE}
    MQ->>Pe: entrega (prefetch 10)
    Pe->>Pe: deduplica, calcula hora limite, cria pedido
    Pe->>MQ: publish pedido.criado
    Pe-->>MQ: ack
    MQ->>F: entrega
    F->>F: menor carga com vaga (ou fila de espera)
    F->>MQ: publish pedido.atribuido {versao: 1}
    F-->>MQ: ack
    MQ->>Pe: entrega
    Pe->>Pe: aplica se versao > versao atual da cópia
```

O `X-Request-Id` da requisição original vai como `correlation_id` em cada mensagem e aparece em todas as linhas de log (`rid=...`). Com `ROTA_LOG=DEBUG`, um `grep rid=<id>` segue o pedido pelos três serviços:

```
gateway-1 rid=demo-rastreio-03 rota.gateway: notificação notif_0d4322… (RAPPI-424244) publicada em notificacao.recebida
pedidos   rid=demo-rastreio-03 rota.pedidos: pedido ped_0d4322… criado a partir de notif_0d4322… (limite …)
frota     rid=demo-rastreio-03 rota.frota: pedido ped_0d4322… atribuído a ent-joao
pedidos   rid=demo-rastreio-03 rota.pedidos: cópia de ped_0d4322… atualizada: entregador ent-joao (v1, criacao)
```

**Confirmação de entrega:** quem decide é a Frota, porque ela é a dona de "quem leva o quê":

```mermaid
sequenceDiagram
    participant E as Entregador
    participant G as gateway
    participant Pe as pedidos
    participant F as frota
    E->>G: POST /pedidos/{id}/entrega {entregador, código}
    G->>Pe: encaminha
    Pe->>Pe: já entregue? mesmo código → 200 (idempotente)
    Pe->>F: POST /interno/pedidos/{id}/liberar (sem lock nenhum em mãos)
    F->>F: é o responsável ATUAL? libera a vaga, guarda o código
    F-->>Pe: 200 {versao} ou 409 "somente o entregador responsável…"
    Pe->>Pe: registra entregue_em / entregue_atrasado
    Pe-->>E: 200 ENTREGUE
    F->>F: vaga livre → despacha o mais urgente da espera → pedido.atribuido
```

Se Pedidos cair entre o "liberar" e o registro, o entregador repete a confirmação. A Frota responde 200 de novo (idempotente pelo código) e Pedidos registra. Nada fica pela metade de forma permanente.

## 7.5 O que vai pelo broker e o que vai por HTTP

| Interação | Meio | Por quê |
|---|---|---|
| Notificação recebida | **broker** | Rajada, e o produtor (webhook) não pode esperar. É o caso clássico de fila. |
| Pedido criado / recalculado → frota | **broker** | Pedidos não precisa da resposta para seguir. Se a frota estiver fora, os eventos esperam. |
| Atribuição / espera → pedidos | **broker** | Mesmo motivo, no sentido inverso. |
| Confirmar entrega, redespachar | HTTP síncrono | O entregador precisa de um **sim ou não agora** (é o responsável? tem vaga?). Por fila, ele receberia "aceito" e só descobriria o 409 depois. |
| Consultas (pedidos, entregadores, alertas, métricas) | HTTP síncrono | Leitura com resposta imediata. |
| Declarar janela de trânsito | HTTP síncrono + recálculo assíncrono | Devolve a versão nova na hora (202). O trabalho pesado (recalcular tudo) segue em segundo plano. |

Toda chamada HTTP interna tem timeout (10 s, e 2 s nas métricas). Serviço que não responde vira **503 + `Retry-After`** para o cliente, com a mensagem `"serviço X indisponível; tente novamente em instantes"`, nunca uma thread presa.

## 7.6 Mensageria: como garantimos que nenhuma mensagem se perde

**Topologia** (declarada por todos os serviços na subida; declarar de novo é idempotente, então a ordem de subida não importa):

| Fila | Recebe (routing key) | Produtor → consumidor | Consumidores × prefetch |
|---|---|---|---|
| `pedidos.notificacoes` | `notificacao.recebida` | gateway → pedidos | 4 × 10 |
| `frota.pedidos` | `pedido.criado`, `pedido.recalculado` | pedidos → frota | 2 × 10 |
| `pedidos.frota` | `pedido.atribuido`, `pedido.aguardando` | frota → pedidos | 2 × 10 |
| `rota.mortas` | dead-letter de todas as acima | — | inspeção manual |

**As garantias, camada por camada:**

| Onde | Mecanismo | O que evita |
|---|---|---|
| Produtor | **Publisher confirms**: `publicar` só retorna depois de o broker confirmar que gravou. O gateway só responde 202 depois disso. | Aceitar uma notificação que ficou só na memória de um processo que pode morrer |
| Produtor | `mandatory=True` | Mensagem publicada sem fila de destino sumir em silêncio (vira erro) |
| Produtor | Broker fora: gateway responde **503 + Retry-After**. Pedidos e Frota marcam o evento como **não anunciado** e uma varredura periódica republica (caixa de saída) | Perder evento quando o broker cai no meio de um fluxo |
| Broker | Filas **quorum**, duráveis, mensagens persistentes, volume Docker | Perder mensagens quando o broker reinicia (demonstrado no passo 5 da demo) |
| Consumidor | **ack manual**, só depois de o estado ser gravado | Consumidor morrer no meio do processamento: a mensagem sem ack volta para a fila e é reentregue |
| Consumidor | **Consumidor idempotente**: impressão digital (notificações), `pedido_id` (frota) e **versão** (atribuições) | A reentrega (pelo menos uma vez) virar pedido duplicado ou sobrescrever estado novo com velho |
| Consumidor | **prefetch 10** por consumidor | Um consumidor lento receber a fila inteira de uma vez (backpressure) |
| Consumidor | Mensagem ilegível ou inválida → `nack` sem devolver → **`rota.mortas`** | Mensagem envenenada travar a fila |
| Consumidor | Erro inesperado → `nack` devolvendo; depois de **5 entregas** (`x-delivery-limit`) o broker manda para `rota.mortas` | Loop infinito de reprocessamento, sem perder a mensagem |
| Conexão | Consumidores reconectam sozinhos com espera crescente (0,5 s até 10 s). Publicadores reabrem a conexão na próxima publicação | Ficar desconectado depois de o broker voltar |

**O que acontece quando algo dá errado** (cada linha tem evidência automatizada):

| Cenário | Comportamento | Evidência |
|---|---|---|
| Consumidor (frota) pausado ou lento | gateway e pedidos seguem aceitando e criando pedidos; eventos esperam em `frota.pedidos` (até 20 já entregues e sem ack no prefetch); ao voltar, ela drena tudo | demo passo 4; `test_frota_parada_eventos_esperam_na_fila` |
| Broker reiniciado com mensagens pendentes | as 60 notificações (inclusive as que estavam sem ack no consumidor pausado) continuam lá; pedidos e frota reconectam sozinhos | demo passo 5 |
| Broker fora | `POST /notificacoes` → 503 + `Retry-After`; nada é aceito sem estar gravado | demo passo 5; `test_broker_fora_gateway_recusa_com_503_e_nada_se_perde` |
| Broker cai depois de um pedido ser criado | pedido marcado "não anunciado"; o monitor republica quando o broker volta | `test_anuncio_adiado_quando_o_broker_cai_e_republicado_depois` |
| Mensagem inválida ou corrompida | vai para `rota.mortas`, o resto segue | demo passo 6; `test_mensagem_invalida_vai_para_a_fila_de_mortas` |
| Falha transitória no tratador | reentregue e processada; falha persistente vai para `rota.mortas` após 5 tentativas | `test_falha_transitoria_reentrega_e_limite_manda_para_mortas` |
| Mesma notificação reenviada por gateways diferentes | mesmo `notificacao_id` (derivado do conteúdo); 1 pedido; `duplicatas_recebidas` conta | demo passo 3; `test_mesma_notificacao_em_rajada_gera_um_pedido` |
| Eventos de atribuição fora de ordem ou repetidos | o de versão menor ou igual é descartado | `test_evento_fora_de_ordem_e_descartado`; na carga real, 2 eventos velhos ou repetidos foram descartados (`eventos_obsoletos_descartados: 2`) |

> **Semântica de entrega:** *pelo menos uma vez* no broker + consumidor idempotente = efeito
> *exatamente uma vez* no estado. É a promessa que o doc 03 (seção 3.6) fazia para a Entrega 2.

## 7.7 Consistência entre os serviços (prévia do item 5)

Esta etapa já precisou resolver consistência, porque o responsável por um pedido existe em dois lugares. A análise completa e o teste de conflito entram na entrega final. O que está implementado:

- **Um dono por dado.** Frota é a dona de "quem leva o pedido". Pedidos guarda uma **cópia** atualizada por evento (consistência eventual da cópia, forte no dono).
- **Versão monotônica** em cada atribuição. A cópia só aceita versão maior, então evento atrasado ou duplicado não desfaz o estado mais novo.
- **Decisões que exigem a verdade consultam o dono.** A confirmação de entrega pergunta à Frota em vez de confiar na cópia (uma cópia defasada deixaria o entregador antigo confirmar depois de um redespacho). O teste `test_ponta_a_ponta` cobre exatamente esse caso: o entregador antigo recebe 409.
- **Leitura após a própria escrita no redespacho:** a resposta do `POST .../redespacho` usa o que a Frota acabou de decidir, mesmo que a cópia em Pedidos ainda não tenha recebido o evento.
- **Auditoria distribuída** (`GET /api/v1/auditoria`): roda as invariantes locais de cada serviço. Depois espera o sistema ficar **quieto** (filas vazias, nada em processamento e duas fotos iguais com 300 ms de intervalo) e compara, pedido a pedido, a cópia de Pedidos com a Frota (responsável, versão, entregue). A carga só termina "OK" se essa verificação cruzada passar.

## 7.8 Resultados desta etapa

**Testes automatizados:** 60, todos passando (`python -m unittest discover -s tests -t .`). São os 50 da Entrega 1, inalterados, mais 10 em `tests/test_distribuido.py`, que sobem gateway, pedidos e frota com servidores HTTP reais e o broker em memória. Esse broker imita ack, devolução, limite de entregas e fila de mortas. Os testes rodam sem Docker.

**CI:** o job `distribuido` sobe o `docker compose` de verdade no GitHub Actions, roda a demonstração com as falhas (pause, stop/start do broker, mensagem inválida) e depois a carga com auditoria cruzada.

**Carga distribuída** (`python scripts/carga.py`, 50 clientes, sistema recém-iniciado; Windows 11 + Docker Desktop, Python 3.13):

```
requisições: 5463 em 20.98 s  ->  260 req/s
operação          qtd   p50 ms   p95 ms   p99 ms   máx ms
confirmar          24    151.7    314.7    325.3    327.0
listar            420    175.1    363.3    421.1    517.5
notificar        5000    186.7    387.2    487.4   1220.8
redespachar        16    136.4    295.8    298.2    298.9
  notificar 202: 5000   confirmar 200/409: 23/1   redespachar 200/409: 5/11
auditoria: ok, verificacao_cruzada: true, oraculo_executado: true, 3716 pedidos
RESULTADO: OK — nenhuma falha e todas as invariantes preservadas
```

Zero respostas inesperadas, zero mensagens perdidas e as duas visões (Pedidos × Frota) idênticas no fim. A vazão ficou **menor** que a do single-node da Entrega 1 (410 req/s no doc 04). Isso é esperado: cada notificação agora atravessa balanceador → gateway → broker com confirmação de gravação em disco → consumidor, com dois saltos de rede a mais e um `fsync`, em troca de durabilidade e isolamento de falhas. Medir onde está o gargalo, com metodologia, é o item 4 da entrega final; este número **não é o benchmark**, só a prova de que o fluxo aguenta a rajada sem perder nada.

**Painel no modo distribuído:** o quadro "Serviços" mostra cada nó e a profundidade das filas.

![Dashboard no modo distribuído, com o quadro Serviços e as filas do RabbitMQ](img/dashboard-distribuido.png)

Com a frota pausada (`docker compose pause frota`), o painel mostra o sistema **degradado**, mas o resto continua funcionando:

![Dashboard com a frota fora: status "Degradado: frota sem resposta"](img/dashboard-degradado.png)

## 7.9 Limitações da Milestone 2 e como a entrega final as resolveu

| Limitação na Milestone 2 | Situação na entrega final |
|---|---|
| Estado de **pedidos** e **frota** só em memória: reiniciar o container apagava os pedidos dele | **Resolvido.** SQLite em volume, gravado antes de cada ack/resposta e recarregado na subida. A demo de falhas mata os dois com SIGKILL sob carga sem perder nada (doc 10) |
| RabbitMQ com 1 nó | **Resolvido.** Cluster de 3 nós; cada fila quorum tem réplica nos 3 e sobrevive à queda de 1 (demo de falhas, passo 4) |
| Recálculo de trânsito sequencial | **Resolvido.** Pool de processos (item 3, doc 09) |
| `/interno/*` sem autenticação | **Resolvido.** Token compartilhado entre os serviços (`X-Rota-Token`); token de admin nas rotas de administração (doc 10) |
| Vazão menor que o single-node | **Medido e explicado** no benchmark (doc 09) |
| `pedidos` e `frota` com 1 instância cada | **Continua.** Durante o reinício (alguns segundos) as consultas e comandos daquele serviço respondem 503 + `Retry-After`, mas a ingestão segue e nada se perde. Ter réplica ativa exigiria particionar pedidos por restaurante e eleger um líder para a frota (doc 10, 10.6) |

## 7.10 Mapa do código novo

```
rota/distribuido/
  __main__.py     sobe um serviço: python -m rota.distribuido gateway|pedidos|frota
  mensagens.py    contrato: exchanges, filas, routing keys, envelope, ids determinísticos
  barramento.py   RabbitMQ (pika) e broker em memória: publicar com confirmação, consumir com ack
  gateway.py      borda sem estado: publica notificações, encaminha, agrega métricas, auditoria cruzada
  pedidos.py      ServicoPedidos(Nucleo): herda o núcleo da Entrega 1, consome notificações e atribuições
  frota.py        ServicoFrota: capacidade, fila de espera por urgência, liberar, redespacho
  cliente.py      HTTP entre serviços, com timeout, token interno e retry só para o que é idempotente
  persistencia.py SQLite por serviço (entrega final): grava antes do ack, revisão por entidade
rota/paralelo.py  recálculo em vários processos (entrega final, item 3)
Dockerfile, docker-compose.yml, deploy/nginx.conf, deploy/rabbitmq.conf, .env.example, requirements.txt (pika)
scripts/demo_distribuida.py     mensageria: fluxo, duplicata, consumidor parado, broker reiniciado
scripts/demo_consistencia.py    item 5: conflitos simultâneos
scripts/demo_falhas.py          item 6: crash de cada serviço e queda de um nó do broker, com carga
scripts/benchmark.py            itens 3 e 4 (orquestra bench_paralelo.py e gerador_carga.py)
scripts/grafico_bench.py        gráficos SVG do doc 09
tests/test_distribuido.py       17 testes do modo distribuído (sem Docker)
tests/test_paralelo.py          paralelo == sequencial
```

Mudanças no código da Entrega 1 (todas compatíveis, e os 50 testes antigos continuam passando): a validação da notificação virou a função `validar_notificacao`, reaproveitada pelo gateway e pelo consumidor. O servidor HTTP aceita uma tabela de rotas por serviço e propaga o `X-Request-Id`. `Pedido` ganhou dois campos usados só no modo distribuído. O painel ganhou o quadro "Serviços".
