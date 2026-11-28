# 8. Registro de uso de IA: Entrega 2 (Milestone 2 e entrega final)

> Critério da rubrica: **Artificial Intelligence Usage and Documentation**. Continua o [doc 05](05-registro-uso-ia.md),
> que cobre a Entrega 1. A numeração das decisões e dos erros segue a de lá.

## 8.1 Contexto

| | |
|---|---|
| Ferramenta | Claude Code (extensão do VS Code), modelo Claude Opus 5.5 |
| Quando | 09 e 10/11/2026 |
| Quem conduziu a sessão | Gabriel França |
| O que a IA fez | leu o código e os docs da Entrega 1, propôs a divisão em serviços, escreveu o código do modo distribuído, a infraestrutura (Dockerfile, compose, nginx, CI), os testes, a demo e este rascunho de documentação; subiu os containers e rodou testes, demo e carga na máquina do Gabriel |
| O que a equipe precisa fazer | revisar cada decisão abaixo (coluna "Decisão da equipe"), rodar a demo, ler o código de `rota/distribuido/` e preencher a seção 8.7. **Este registro só fica completo com isso.** |

## 8.2 Prompts relevantes

| # | Prompt (resumo fiel) | O que a IA respondeu ou fez |
|---|---|---|
| P1 | "Agora precisamos fazer a parte 2 do projeto; vou mandar os requisitos e a gente vai fazendo um por um." | Leu o README e a estrutura do repositório. Apontou que o `CLAUDE.md` da pasta pai era de outro projeto e não seria aplicado. |
| P2 | Enunciado da Entrega 2 + rubrica (8 critérios) + trecho do plano de ensino (AV2: 30% segunda entrega / 30% entrega final; Milestone 2 em 16/11, Milestone 3 em 30/11) + a pergunta: "a entrega final é 29/11, mas o plano fala em Milestone 2 dia 16/11, como fica?" | Interpretou como **um projeto avaliado em dois marcos**: em 16/11 os itens 1 e 2 + orquestração + log de IA; em 29/11 os itens 3 a 6 + segurança + apresentação. Recomendou **confirmar com o professor**. Lembrou que "segurança básica" aparece na AV2, mas não na rubrica. |
| P3 | "Faça então TUDO que tenha que fazer apenas para a Milestone 2." | Implementou o que está no doc 07: serviços, broker, compose, testes, CI, demo e docs. |

## 8.3 Decisões propostas pela IA nesta etapa

"Decisão da equipe" fica em aberto até a revisão. Troquem por **Aceita**, **Modificada** ou **Rejeitada**, com a justificativa de vocês.

| # | Proposta da IA | Alternativas consideradas | Justificativa dada pela IA | Decisão da equipe |
|---|---|---|---|---|
| D14 | Três serviços: **gateway** (sem estado), **pedidos**, **frota** | 1 núcleo + workers; microsserviço por entidade (restaurante, notificação, alerta…) | Separar só onde há dono diferente do dado. A capacidade do entregador é global, e os pedidos se dividem por restaurante. Trânsito, alertas e monitor ficaram em Pedidos (doc 07, 7.3) | *a preencher* |
| D15 | **RabbitMQ** como broker | Kafka | O problema é fila de trabalho com ack por mensagem, reentrega e fila de mortas (o RabbitMQ faz isso nativamente). Kafka brilha em log replayável e altíssima vazão, que não é o nosso gargalo, e pede mais infraestrutura | *a preencher* |
| D16 | Eventos pelo broker; **comandos que precisam de sim/não por HTTP** | tudo pelo broker (request/reply); gRPC, como previa o doc 01 | Confirmar e redespachar precisam de resposta imediata (409). O HTTP reaproveita servidor, rotas e formato de erro da Entrega 1; gRPC traria geração de código sem ganho aqui | *a preencher* |
| D17 | Filas **quorum** + `x-delivery-limit` 5 + fila de mortas | filas clássicas; descartar mensagem com erro | Duráveis, contam entregas (evita loop infinito) e são o tipo replicado que a entrega final vai usar | *a preencher* |
| D18 | **Publisher confirms** e gateway só responde 202 depois da confirmação | publicar sem confirmação (mais rápido) | Sem confirmação, um 202 podia ser dado a uma mensagem que nunca chegou ao broker | *a preencher* |
| D19 | **Id determinístico** `notif_<impressão digital>` e `ped_<impressão digital>` | uuid aleatório (como na Entrega 1); gateway consultar Pedidos para saber se é duplicata | Qualquer réplica gera o mesmo id para a mesma notificação, sem coordenação. Consultar Pedidos acoplaria a ingestão a ele, e a rubrica pede produtor e consumidor independentes | *a preencher* |
| D20 | "Caixa de saída" simplificada: pedido/atribuição marcado como **não anunciado** e republicado pelo monitor/varredura | lançar erro e devolver a mensagem; tabela outbox em banco | Sem banco nesta etapa. A marca no próprio objeto + varredura periódica cobre o broker cair entre gravar e publicar | *a preencher* |
| D21 | **Versão** em cada atribuição; a cópia em Pedidos só aceita versão maior | aplicar na ordem de chegada | Com 2 consumidores, eventos podem chegar fora de ordem (aconteceu na carga real: 2 descartados) | *a preencher* |
| D22 | Confirmação de entrega **pergunta à Frota** (dona) em vez de confiar na cópia | Pedidos decidir pela cópia | A cópia pode estar defasada logo após um redespacho, e o entregador antigo conseguiria confirmar | *a preencher* |
| D23 | Frota com **um único lock** | locks por entregador, como na Entrega 1 | Decisões em microssegundos, sem I/O sob lock. O paralelismo entre restaurantes ficou em Pedidos | *a preencher* |
| D24 | **2 réplicas do gateway + nginx** | 1 gateway | Mostra na prática que o gateway não tem estado e prepara o failover da entrega final | *a preencher* |
| D25 | **Auditoria distribuída** com espera de quiescência (duas fotos iguais em 300 ms) | auditar cada serviço isolado | É a única forma de provar que Pedidos e Frota concordam; a foto dupla evita falso positivo com mensagem em trânsito | *a preencher* |
| D26 | **Broker em memória** para os testes automatizados (mesma semântica de ack/devolução/mortas) | testes só com Docker | A suíte continua rodando sem instalar nada; o RabbitMQ real é testado no job `distribuido` do CI | *a preencher* |
| D27 | `ServicoPedidos` **herda** de `Nucleo` | reescrever o serviço do zero; refatorar `nucleo.py` em base + frota | Reaproveita o código já testado (views, recálculo, monitor, locks) sem mexer no `nucleo.py`, o que quebraria as âncoras do `scripts/mutacoes.py` | *a preencher* |

## 8.4 Ideias descartadas durante a sessão

| Ideia | Por que a IA descartou |
|---|---|
| Usar a API de gerenciamento do RabbitMQ para contar mensagens (prontas + sem ack) | As estatísticas dela são amostradas a cada 5 s por padrão: a auditoria e o painel veriam números velhos. Usamos `queue_declare(passive=True)` (tempo real, só prontas) + o contador de mensagens em processamento de cada serviço |
| Um modo "tudo num processo" com broker em memória para rodar sem Docker | Na apresentação pareceria que o sistema ainda é single-node, que é justamente o que a rubrica pune. O broker em memória ficou só nos testes |
| O gateway devolver 200 para duplicata (como na Entrega 1) | Exigiria estado compartilhado entre réplicas ou consulta síncrona a Pedidos. Agora toda notificação aceita recebe 202 com o mesmo id; a duplicata aparece em `duplicatas_recebidas` |
| Lock distribuído para a capacidade do entregador | Desnecessário com um único dono (Frota) |
| Demonstrar o consumidor parado com `docker compose stop frota` | Com o estado em memória, parar a frota apagaria as agendas. A demo usa `pause` e a limitação está documentada (doc 07, 7.9) para a entrega final |

## 8.5 Erros encontrados e corrigidos durante a sessão

| # | Problema | Como apareceu | Correção |
|---|---|---|---|
| E19 | Porta 8080 já ocupada por outro container da máquina (`evolution-api`, de outro projeto) | `docker compose up` falhou ao publicar a porta | porta do balanceador configurável (`ROTA_PORTA_HOST`). A IA **não** mexeu no container que não era do projeto (ver E8 no doc 05) |
| E20 | Demo dizia "eventos acumulando na fila", mas a fila mostrava 0 | 1ª execução real do `demo_distribuida.py`: com 2 consumidores × prefetch 10, as 20 mensagens já tinham sido entregues à frota pausada, **sem ack**, e a contagem de prontas não as inclui | a demo manda 50 (e 60 no passo do broker) e explica na tela as que estão no prefetch. É o comportamento correto do backpressure; o erro era da expectativa |
| E21 | `BrokenPipeError` registrado como "erro inesperado" (500) depois de despausar um serviço | logs da frota e de pedidos após o passo 4: o gateway desistiu da chamada (timeout de 2 s) e o serviço, ao voltar, respondeu num socket fechado, tentando escrever um 500 por cima | cliente que desistiu virou evento normal (`http_cliente_desistiu`, log INFO), sem segunda escrita |
| E22 | Logs `ERROR` do pika a cada conexão que caía (broker reiniciado, máquina suspensa) | logs depois do passo 5 | logger do pika em CRITICAL; o nosso WARNING ("reconectando em N s") já diz o que acontece |
| E23 | **Depois de recriar os containers, o nginx mandou requisições para a frota** (404 em `POST /notificacoes`) | teste manual após `docker compose up`: o nginx ainda usava o IP antigo do gateway, já reaproveitado pela frota. A re-resolução de DNS (`resolve`) falhou durante a recriação e só se corrigiu dezenas de segundos depois | `depends_on: … restart: true` no balanceador: o compose reinicia o nginx sempre que recria um gateway. A frota rejeitou as requisições (rota inexistente), então não houve estrago, mas a janela existia |
| E24 | Demo falhava no passo 2 se rodada depois da carga | a carga lota a frota (15 vagas, milhares esperando): o pedido novo vai para a fila de espera e o redespacho dá 409, que é o comportamento correto | a demo detecta a frota cheia e pede um sistema recém-iniciado; no CI, a demo roda antes da carga |
| E25 | Passo 6 da demo mostrava `frota.pedidos=61` | a frota ainda estava no intervalo de reconexão (até 10 s) depois do restart do broker | o passo 5 espera o sistema inteiro ficar quieto e mostra a frota drenando |
| E26 | Erro da própria IA: um comando de teste deixou um `cat` lendo a entrada padrão e o terminal ficou preso | durante os testes manuais | comando abortado e substituído pelo script de demo, que virou o teste dos cenários de falha |

## 8.6 Entrega final (27 e 28/11): itens 3 a 6 e segurança

### Prompts

| # | Prompt (resumo fiel) | O que a IA respondeu ou fez |
|---|---|---|
| P4 | "Vou te mandar tudo que tem que fazer aí, e você implementa TUDO de uma vez." | Avisou que a Milestone 2 **não tinha sido commitada** (tudo ainda local) e sugeriu commitar antes, em separado. |
| P5 | O enunciado completo da Entrega 2 de novo + as 8 rubricas | Implementou os itens 3 a 6 + segurança + relatórios (docs 09 e 10) + roteiro da apresentação, testando cada parte com o Docker real. |

### Decisões propostas pela IA

| # | Proposta da IA | Alternativas consideradas | Justificativa dada pela IA | Decisão da equipe |
|---|---|---|---|---|
| D28 | Tarefa paralela = **recálculo das horas limite** quando o trânsito muda | paralelizar a ingestão; paralelizar entre containers por uma fila de trabalho | É CPU puro (simula o trajeto minuto a minuto × todas as janelas), roda sobre TODOS os pedidos em aberto e a função já era pura desde a Entrega 1. A ingestão é dominada por I/O (broker, disco) | *a preencher* |
| D29 | **Processos** (`ProcessPoolExecutor`), não threads | threads; workers em outros containers | O GIL impede ganho com threads em código CPU. Processos no mesmo container evitam rede e serialização extra para um trabalho de segundos | *a preencher* |
| D30 | `forkserver` em vez de `fork` | `fork` (padrão no Linux até o Python 3.13) | O processo de pedidos tem várias threads com locks em uso (pika, HTTP, núcleo); `fork` copiaria um lock travado para o filho | *a preencher* |
| D31 | Recálculo em 3 fases (coleta sob locks → cálculo sem locks → aplicação sob locks), segurando a leitura do trânsito o tempo todo | calcular com os locks em mãos (como na Entrega 1) | Só a fase do meio paraleliza; as outras duas medem e explicam o limite (Amdahl) | *a preencher* |
| D32 | **SQLite por serviço, gravado antes do ack** | réplica ativa de pedidos/frota; Postgres compartilhado; reconstruir o estado relendo o broker | Garante "não perde nada" com uma dependência só da biblioteca padrão. Réplica ativa exigiria eleição de líder e particionamento, fora do prazo | *a preencher* |
| D33 | Coluna `rev` no SQLite + repositório como **folha** na hierarquia de locks | gravar fora dos locks | Gravação velha nunca sobrescreve nova; repositório-folha impede deadlock (E28) | *a preencher* |
| D34 | **Cluster RabbitMQ de 3 nós** com filas quorum e reconciliação contínua de réplicas | 1 nó (Milestone 2); espelhamento clássico (removido no RabbitMQ 4) | Replicação de verdade (Raft) para a AV2 ("replicação configurada") e para derrubar um nó na demo | *a preencher* |
| D35 | Cliente AMQP com **lista de nós** e rodízio a cada conexão | balanceador TCP na frente do broker | Failover sem mais um componente; cada serviço começa num nó diferente | *a preencher* |
| D36 | "Crash" na demo = **SIGKILL no processo dentro do container** + `init: true` | `docker kill`; `docker stop` | `docker kill` não dispara o restart automático (testado, E30); o crash é o cenário real | *a preencher* |
| D37 | Modelo de consistência: **forte no dono, eventual com versão nas cópias** | forte em tudo (2PC); eventual em tudo | doc 10, 10.1 | *a preencher* |
| D38 | Token interno (`X-Rota-Token`) + token de admin + limite de taxa + CSP no nginx + containers só-leitura | mTLS; usuário por serviço no RabbitMQ | Práticas básicas com custo baixo e testáveis; o que ficou de fora está listado no doc 10 | *a preencher* |
| D39 | Benchmark com cliente **dentro da rede Docker** e estado zerado por rodada | rodar a carga do Windows | O encaminhamento de portas do Docker Desktop e o `TIME_WAIT` do Windows distorcem o número (doc 04, 4.4) | *a preencher* |

### Problemas encontrados e corrigidos

| # | Problema | Como apareceu | Correção |
|---|---|---|---|
| E27 | O cluster do RabbitMQ não subia: o nó 1 ficava preso em "peer discovery" | 1ª subida do compose novo: nós 2 e 3 esperavam o 1 ficar saudável, e o 1 esperava achar os outros antes de ficar pronto | os 3 nós sobem juntos; o RabbitMQ 4 escolhe a semente sozinho |
| E28 | **Deadlock possível** no recálculo: alertas publicados DENTRO da transação do SQLite | revisão do código pela própria IA, antes de rodar: `publicar` pega o lock dos alertas e grava no repositório; o recálculo segurava o repositório e pedia o lock dos alertas (ordem invertida) | alertas acumulados e publicados depois do commit; regra "repositório é folha" documentada |
| E29 | `ultimo_recalculo` dizia "8 processos" num recálculo de 41 pedidos, que roda sequencial (abaixo do limiar) | métricas da 1ª carga com o recálculo paralelo | `processos_para(n)` informa os processos realmente usados |
| E30 | `docker kill` **não** reinicia o container (o Docker trata como parada manual) | teste isolado antes de escrever a demo: `RestartCount=0` | a demo faz crash de verdade (SIGKILL dentro do container, com `init: true`): `RestartCount=1` |
| E31 | Benchmark não rodava dentro do container (`No module named 'tests'`) | 1º teste do `bench_paralelo.py` no container | `tests/` passou a ir para a imagem (o gerador de carga sintética é o mesmo dos testes) |
| E32 | "1 processo" no benchmark caía no caminho sequencial e não media o custo do pool | 1ª execução: 1 processo ≈ sequencial | opção `sempre_pool` só para o benchmark: com 1 processo mede só a sobrecarga (pickle + IPC) |
| E33 | **A 1ª medição do recálculo no serviço estava injusta**: cada repetição declarava uma janela nova, o trânsito crescia (1 → 10 janelas) e o tempo sequencial subia de 3 s para 18 s; os 8 processos foram medidos depois, com mais janelas | leitura dos números brutos pela IA antes de usá-los | recálculo **forçado** pela API de admin (mesmo trânsito, mesmos pedidos, mesmo trabalho), trocando os processos em tempo de execução e alternando a ordem 1/8. Os números da 1ª rodada foram descartados |
| E34 | A fase de aplicação do recálculo levava 2,5 a 7,7 s para 10 mil pedidos: gravava no SQLite **todos** os pedidos, até os que não mudaram de prazo | mesma medição (fase "aplicação" > fase "cálculo" com 8 processos) | o recálculo normal grava só os pedidos cujo prazo mudou (os outros são refeitos na subida, se o processo cair). O forçado continua gravando tudo, e é ele que o benchmark mede: a pior hipótese |
| E36 | A demo de falhas acusou "4 037 pedidos para 4 036 aceitas" | 1ª execução: quando o gateway-1 morreu no meio de uma requisição, o nginx respondeu 502 com uma página **HTML**; o cliente da demo tentou ler como JSON e a thread morreu sem reenviar. O gateway já tinha publicado aquela notificação: o pedido existia, mas o cliente nunca soube | o cliente trata resposta não-JSON e reenvia no 502, como uma plataforma real; a impressão digital deduplica. Na execução seguinte: 3 858 aceitas = 3 858 pedidos |
| E37 | A demo esperava a fila da frota "drenar" com a carga ainda rodando, e esgotava o tempo | 2ª execução: as 4 plataformas mandavam mais rápido do que a frota consome nesta máquina (o gargalo do doc 09) | carga a ~30/s; a demo confere que o serviço **voltou a consumir** (mensagens processadas em 5 s). A drenagem total é conferida no fim, com a carga parada |
| E38 | Na demo de consistência, um redespacho com 200 aparecia como "ENTREGUE" e outro "→ ent-extra-1" mostrava o responsável ent-extra-0 | 1ª execução: a resposta trazia o estado **atual** do pedido, que outra requisição já tinha mudado | a resposta do redespacho passou a trazer também `decisao_frota` (de quem, para quem, versão, se mudou); a demo ordena pela versão. Fica visível a serialização v2 → v9 |
| E35 | Benchmark do sistema abortou com `500 Internal Server Error` da API do **Docker Desktop** no `compose up --wait` | rodada longa do benchmark | erro do Docker, não do rota: o orquestrador tenta o `up` de novo até 3 vezes |

## 8.7 Registro individual (cada integrante preenche)

> A rubrica pede "showing exactly what you asked, what you fixed, and that you understand every
> single line". O código desta etapa foi escrito quase todo pela IA a partir de um pedido amplo
> (P3), então este é o ponto mais importante do registro.

Sugestão de divisão, seguindo as áreas da Entrega 1 (ajustem):

| Integrante | Revisa e defende | Perguntas que precisa saber responder |
|---|---|---|
| Gabriel França | doc 07 7.3–7.4, `gateway.py`, divisão dos serviços | Por que a frota é separada de pedidos? Por que o gateway não tem estado? O que acontece com um webhook se pedidos estiver fora? |
| Caio Leimig | `docker-compose.yml`, `Dockerfile`, `deploy/nginx.conf`, CI | O que o `restart: true` resolve (E23)? Por que o painel do RabbitMQ só escuta em 127.0.0.1? Como o compose decide a ordem de subida? |
| Fernando Soares | `barramento.py`, `mensagens.py`, doc 07 7.6 | Quando a mensagem é confirmada (ack)? O que é prefetch e o que ele mostrou na demo (E20)? O que leva uma mensagem para `rota.mortas`? |
| Ramsés Cordeiro | `pedidos.py`, `frota.py`, doc 07 7.7, demo | Por que a confirmação pergunta à frota? Para que serve a versão da atribuição? O que é a "caixa de saída"? |

Para cada um: **o que perguntei à IA (ou revisei), o que mudei, o que não entendi de primeira e como resolvi.**

### Gabriel França
*a preencher*

### Caio Leimig
*a preencher*

### Fernando Soares
*a preencher*

### Ramsés Cordeiro
*a preencher*
