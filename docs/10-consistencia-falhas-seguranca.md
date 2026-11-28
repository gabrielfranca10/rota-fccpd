# 10. Consistência, tolerância a falhas e segurança

> Itens **5 (consistência)** e **6 (tolerância a falhas)** do enunciado, e as **práticas básicas de
> segurança** da AV2. Demonstrações: `python scripts/demo_consistencia.py` e
> `python scripts/demo_falhas.py` (as duas também rodam no CI).

## 10.1 O modelo de consistência escolhido

**Consistência forte no dono de cada dado; consistência eventual, com convergência garantida por
versão, nas cópias.** Cada dado tem exatamente **um** serviço dono. Toda decisão sobre ele é
tomada ali, numa seção crítica, e gravada em disco antes de ser confirmada a alguém. As outras
partes do sistema têm cópias que podem ficar alguns milissegundos para trás, mas nunca regridem
e sempre convergem para o valor do dono.

| Dado | Dono | Modelo | Como |
|---|---|---|---|
| Notificação (e "já recebi esta?") | pedidos | **forte** | id derivado do conteúdo + "verificar e inserir" numa seção crítica só |
| Pedido: hora limite, status, entrega | pedidos | **forte** | locks por restaurante (Entrega 1) + gravação no SQLite dentro da seção crítica |
| Quem leva cada pedido, capacidade, fila de espera | frota | **forte** | um lock; "tem vaga?" e "atribui" na mesma seção crítica; gravado antes de responder |
| Cópia de "quem leva" em pedidos | frota → pedidos | **eventual** | evento `pedido.atribuido` com **versão monotônica**; a cópia só aceita versão maior |
| Hora limite que a frota usa para ordenar a espera | pedidos → frota | **eventual** | evento `pedido.recalculado` com `transito_versao`; versão velha é ignorada |
| Mensagens no broker | cluster RabbitMQ | **forte** (Raft) | fila quorum: confirmação ao produtor só depois de gravada na maioria (2 de 3 nós) |

**Por que este modelo serve ao rota.** Os erros que o domínio não tolera são decisões que
não se desfazem: entregador acima da capacidade, dois códigos de entrega aceitos, pedido em
dobro. Essas decisões são **fortes**: um único lugar decide, uma vez, e grava. Já o que é
**exibido** (o responsável na lista de pedidos, a ordem da fila de espera) tolera ficar alguns
milissegundos atrasado, desde que nunca volte para trás. Por isso é eventual, com versão.

**Alternativas descartadas:**
- *Forte em tudo* (transação distribuída, 2PC, entre pedidos e frota): toda ingestão dependeria
  da frota estar no ar, e a latência somaria os dois serviços. Com a frota fora, nenhuma
  notificação seria aceita.
- *Eventual em tudo* (cada serviço decide sozinho e depois reconcilia): duas réplicas poderiam
  dar a mesma vaga a dois pedidos, e a reconciliação teria de desfazer uma entrega já combinada.

**A escolha em cada falha (CAP na prática).** Na **ingestão**, preferimos disponibilidade: o
gateway aceita a notificação desde que o broker a tenha gravado, mesmo com pedidos ou frota fora.
Nas **decisões**, preferimos consistência: se a frota está fora, confirmar uma entrega devolve
503 (tente de novo), nunca um "sim" sem a palavra da dona. Com menos de 2 nós do broker no ar, as
filas param e o gateway devolve 503: não aceitamos nada que não esteja replicado.

## 10.2 Conflitos e atualizações simultâneas: como cada um é resolvido

| Conflito | Quem serializa | Resultado garantido | Evidência |
|---|---|---|---|
| A mesma notificação chega 40× ao mesmo tempo pelos 2 gateways | pedidos (seção crítica da deduplicação) | 1 pedido; `duplicatas_recebidas = 39` | demo de consistência, passo 1; `test_mesma_notificacao_em_rajada_gera_um_pedido` |
| 10 redespachos disputam a última vaga de um entregador | frota (lock único) | exatamente 1 × 200 e 9 × 409; capacidade nunca estoura | demo, passo 2; `test_disputa_pela_ultima_vaga` |
| O mesmo pedido: 8 redespachos + 4 confirmações juntos | frota | cada redespacho vencedor sobe a versão; só o responsável **daquele instante** confirma; no máximo um código vence; depois de entregue, nada muda | demo, passo 3; `test_redespachos_e_confirmacoes_ao_mesmo_tempo_no_mesmo_pedido` |
| 6 confirmações com códigos diferentes | frota | 1 × 200, 5 × 409 | `test_dois_entregadores_confirmam_com_codigos_diferentes` |
| Eventos de atribuição chegam fora de ordem (2 consumidores, reentrega) | versão na cópia de pedidos | o mais velho é descartado; a cópia nunca regride | `test_evento_fora_de_ordem_e_descartado`; contador `eventos_obsoletos_descartados` |
| Cópia defasada: o entregador antigo tenta confirmar logo após um redespacho | a confirmação consulta a frota, não a cópia | 409 para o entregador antigo | `test_ponta_a_ponta` |
| O cliente lê o pedido logo depois do próprio redespacho | gateway | a resposta já vem com o que a frota decidiu (leitura da própria escrita) | `gateway._redespacho` |
| Gravação velha sobrescreve uma nova no disco | coluna `rev` no SQLite | o `UPSERT` só aceita revisão maior ou igual | `persistencia.py` |

Exemplo real do passo 3 da demo de consistência (ver 10.5 para a execução completa): os 12 pedidos
chegam pelas duas réplicas. Os redespachos que vencem sobem a versão; quando uma confirmação do
responsável da vez vence, todos os comandos seguintes recebem 409 "pedido já entregue". A auditoria
cruzada termina com Pedidos e Frota iguais, campo a campo.

**Como provamos que ficou consistente:** `GET /api/v1/auditoria` espera o sistema ficar parado
(filas vazias, nada em processamento, duas fotos iguais com 300 ms de intervalo). Depois roda as
invariantes de cada serviço e compara, pedido a pedido, a cópia de Pedidos com a Frota
(responsável, versão, entregue). A carga, as três demos e o CI só passam com essa verificação ok.

## 10.3 Tolerância a falhas: os mecanismos

| O que cai | Como é percebido | O que segura os dados | Como volta | Perde algo? |
|---|---|---|---|---|
| **Uma réplica do gateway** | nginx: falha de conexão (`max_fails=1`) | nada a segurar: o gateway não tem estado | nginx manda tudo para a outra na mesma requisição (`proxy_next_upstream`); o Docker reinicia a réplica | Não. Uma requisição já enviada à réplica que morreu volta 502; a plataforma reenvia e a impressão digital impede duplicata |
| **pedidos** (crash) | a conexão AMQP cai; o painel mostra "fora" | mensagens sem ack voltam para a fila; o estado está no SQLite (gravado **antes** do ack) | `init: true` + `restart: unless-stopped`: o Docker sobe de novo; o serviço relê o disco, refaz o recálculo, republica o que não tinha sido anunciado e drena a fila | Não. O gateway segue aceitando (só precisa do broker) |
| **frota** (crash) | idem | idem; agendas e fila de espera reconstruídas do disco | idem; a varredura republica atribuições | Não. Atribuições esperam na fila `frota.pedidos` |
| **1 nó do RabbitMQ** | conexões dos clientes naquele nó caem | cada fila quorum tem réplica nos 3 nós; o que foi confirmado está na maioria | os 2 nós restantes elegem outro líder (Raft); os clientes reconectam no próximo nó da lista; o nó que volta reentra no cluster e se ressincroniza | Não |
| **O cluster inteiro do broker** | o gateway não consegue publicar | volumes de cada nó | o gateway devolve **503 + `Retry-After`** (nada é aceito sem estar gravado); os serviços reconectam com espera crescente; o que não foi anunciado é republicado (caixa de saída) | Não |
| **Uma chamada HTTP interna** (serviço lento ou fora) | timeout (10 s; 2 s nas métricas) | — | `liberar` (idempotente pelo código) é repetido 3 vezes com espera de 0,2/0,4/0,8 s; o resto vira 503 + `Retry-After` para o cliente | Não |

**Por que "crash" e não `docker kill`.** O Docker trata `docker kill` como parada manual e não
reinicia o container. Testamos isso (doc 08, E30). Um crash de verdade (SIGKILL no processo,
como falta de memória ou um bug fatal) derruba o container, e o Docker o reinicia sozinho. É isso
que a demo faz, de dentro do container.

**Limites conhecidos (o que este desenho NÃO tolera):**
- Enquanto pedidos ou frota reiniciam (5 a 10 s), as **consultas e comandos** daquele serviço
  respondem 503. A ingestão continua, porque fica no broker.
- Perder o **disco** (volume) de pedidos ou frota perde o estado daquele serviço: o SQLite não tem
  réplica. O próximo passo seria particionar pedidos por restaurante com réplicas, ou levar o
  estado para um banco replicado.
- Com **2 dos 3 nós** do broker fora, as filas ficam sem maioria e param. O gateway devolve 503
  até um nó voltar; não há perda, só indisponibilidade da ingestão.
- O SQLite está em `synchronous=NORMAL`: sobrevive à queda do processo ou do container (o que
  testamos), não necessariamente à falta de energia do host. `FULL` resolveria, ao custo de um
  `fsync` por transação.

## 10.4 Persistência sem perder nem duplicar: a ordem das operações

```
mensagem chega ─► trata (memória) ─► GRAVA no SQLite ─► publica eventos ─► ACK
                                            ▲                                  ▲
                    morre aqui: nada gravado, sem ack ─► o broker reentrega,
                    o serviço refaz do zero                                    │
                    morre aqui: gravado, sem ack ─► o broker reentrega; o consumidor vê
                    que a notificação já existe (impressão digital) e não cria outro pedido
```

Os anúncios para o outro serviço são publicados **depois** de gravar. Se a publicação falhar, o
item fica marcado como não anunciado e uma varredura periódica tenta de novo. Na subida, tudo o
que não foi confirmado é anunciado outra vez (o outro lado descarta pela versão). Na hierarquia
de locks, o repositório é uma **folha**: quem o segura não pede outro lock (doc 08, E28).

## 10.5 Resultado das demonstrações

Execuções de 28/11/2026, com o sistema recém-iniciado, na máquina descrita no doc 09 (9.3). A saída
completa está em [`docs/evidencias/`](evidencias/): `demo-consistencia.txt`, `demo-mensageria.txt`,
`demo-falhas.txt` e o log de todos os containers durante a demo de falhas
(`demo-falhas-20261128-145659.log`).

**Consistência** (`demo_consistencia.py`):

| Cenário | Resultado |
|---|---|
| 40 cópias da mesma notificação, ao mesmo tempo, pelos 2 gateways | 40 × 202, **1** id, **1** pedido, `duplicatas_recebidas = 39` |
| 10 redespachos disputando 1 vaga | **1 × 200**, 9 × 409 "entregador destino está no limite de capacidade"; o entregador ficou com 1/1 |
| 1 pedido: 8 redespachos + 4 confirmações do responsável original, juntos | a frota serializou os 8 redespachos (versões **v2 → v9**, cada um a partir do dono anterior); as 4 confirmações receberam 409 "somente o entregador responsável…", porque o pedido já tinha mudado de mãos |
| Auditoria cruzada | ok, Pedidos e Frota idênticos; **7 eventos** de atribuição velhos ou repetidos foram descartados pela versão (fora de ordem por causa dos 2 consumidores) |

**Tolerância a falhas** (`demo_falhas.py`, 4 plataformas mandando ~30 notificações/s o tempo todo):

| Falha provocada | O que se viu |
|---|---|
| crash (SIGKILL) do **gateway-1** | o nginx mandou tudo para o gateway-2 enquanto o Docker reiniciava o gateway-1 (reinícios: 1); nenhuma requisição falhou nesta execução. Numa execução anterior, 2 requisições em voo receberam 502 e foram reenviadas sem duplicar |
| crash do **pedidos** | o gateway continuou aceitando; 63 notificações esperaram na fila; o Docker reiniciou o serviço, que leu **531 notificações e 531 pedidos** do SQLite e voltou a consumir (404 mensagens nos 5 s seguintes) |
| crash da **frota** | 304 eventos esperaram em `frota.pedidos`; a frota voltou com **985 pedidos, 15 em agendas e 970 na fila de espera**, reconstruídos do disco, e consumiu 155 eventos nos 5 s seguintes |
| queda do nó **rabbitmq-1**, líder da fila de notificações | os 2 nós restantes elegeram o **rabbitmq-3** como novo líder; a carga seguiu (150 notificações aceitas nos 5 s com 2 de 3 nós); os consumidores conectados ao nó morto reconectaram em outro; o nó voltou e reentrou no cluster |
| **Conferência final** | **3 858** notificações aceitas (202) → **3 858** pedidos novos, **0** aceitas não encontradas, **0** duplicatas; auditoria cruzada ok |

Trechos do log (o arquivo completo tem os 9 containers):
```
pedidos  WARNING estado recuperado do disco (/dados/pedidos.db): 531 notificações, 531 pedidos, trânsito v1
frota    WARNING estado recuperado do disco (/dados/frota.db): 985 pedidos, 15 em agendas, 970 na fila de espera
pedidos  WARNING conexão com o broker perdida na fila pedidos.notificacoes (StreamLostError); reconectando em 0.5 s
pedidos  INFO    consumindo a fila pedidos.notificacoes (prefetch 10) no nó rabbitmq-2   (era o rabbitmq-1, que caiu)
```

## 10.6 Segurança básica

| Prática | Onde |
|---|---|
| Segredos fora do código: senha do broker, cookie do cluster, tokens | `.env` (fora do git; modelo em `.env.example`) |
| **Autenticação entre serviços**: pedidos e frota só atendem quem manda o segredo compartilhado (`X-Rota-Token`, comparado em tempo constante); `/health` fica aberto para o healthcheck | `http_api.py` (`ServidorComPool(token=...)`) |
| **Rotas de administração** (`/api/v1/admin/*`, que mexem no relógio e em todos os prazos) exigem `Authorization: Bearer <ROTA_TOKEN_ADMIN>` | `gateway.py` |
| Superfície mínima: só o balanceador publica porta; serviços internos e AMQP ficam na rede Docker; os painéis do RabbitMQ escutam só em `127.0.0.1` | `docker-compose.yml` |
| Containers sem root, sistema de arquivos **só-leitura** (graváveis só `/dados` e `/tmp`) | `Dockerfile`, `docker-compose.yml` |
| **Limite de taxa** por IP no balanceador (429 acima do limite) e limite de corpo (256 KB no gateway, 300 KB no nginx) | `deploy/nginx.conf`, `http_api.py` |
| Cabeçalhos de segurança no dashboard: `Content-Security-Policy` (só scripts do próprio site), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, sem versão do servidor | `deploy/nginx.conf` |
| Validação de entrada **duas vezes**: no gateway e de novo no consumidor (a fila não é fronteira confiável); mensagem que não confere com a impressão digital vai para `rota.mortas` | `nucleo.validar_notificacao`, `pedidos.ao_receber_notificacao` |
| `X-Request-Id` só aceito num formato inofensivo (não injeta nada em log nem em cabeçalho de outro serviço) | `http_api.py` |
| O dashboard escapa todo texto vindo da API antes de pôr no HTML | `static/dashboard.js` (`esc`) |

**O que fica de fora (e diríamos numa revisão):** não há TLS entre os containers (a rede Docker
é privada; em produção, TLS no balanceador e AMQPS no broker); não há usuário por serviço no
RabbitMQ (todos usam o mesmo, com acesso ao vhost inteiro); o token interno é um só para todos os
serviços (o ideal seria mTLS, ou um token por par de serviços).
