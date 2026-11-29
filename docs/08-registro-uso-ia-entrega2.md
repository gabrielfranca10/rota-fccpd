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
| O que a equipe fez | revisou cada decisão (colunas "Decisão da equipe" e "Justificativa da equipe" nas seções 8.3 e 8.6), rodou as demos, leu o código de `rota/distribuido/` e preencheu o registro individual (8.7) |

## 8.2 Prompts relevantes

| # | Prompt (resumo fiel) | O que a IA respondeu ou fez |
|---|---|---|
| P1 | "Agora precisamos fazer a parte 2 do projeto; vou mandar os requisitos e a gente vai fazendo um por um." | Leu o README e a estrutura do repositório. Apontou que o `CLAUDE.md` da pasta pai era de outro projeto e não seria aplicado. |
| P2 | Enunciado da Entrega 2 + rubrica (8 critérios) + trecho do plano de ensino (AV2: 30% segunda entrega / 30% entrega final; Milestone 2 em 16/11, Milestone 3 em 30/11) + a pergunta: "a entrega final é 29/11, mas o plano fala em Milestone 2 dia 16/11, como fica?" | Interpretou como **um projeto avaliado em dois marcos**: em 16/11 os itens 1 e 2 + orquestração + log de IA; em 29/11 os itens 3 a 6 + segurança + apresentação. Recomendou **confirmar com o professor**. Lembrou que "segurança básica" aparece na AV2, mas não na rubrica. |
| P3 | "Faça então TUDO que tenha que fazer apenas para a Milestone 2." | Implementou o que está no doc 07: serviços, broker, compose, testes, CI, demo e docs. |

## 8.3 Decisões propostas pela IA nesta etapa

"Decisão da equipe" preenchida após revisão.

| # | Proposta da IA | Alternativas consideradas | Justificativa dada pela IA | Decisão da equipe | Justificativa da equipe |
|---|---|---|---|---|---|
| D14 | Três serviços: **gateway** (sem estado), **pedidos**, **frota** | 1 núcleo + workers; microsserviço por entidade | Separar só onde há dono diferente do dado. Capacidade do entregador é global; pedidos se dividem por restaurante. | **Aceita** | Separação ficou clara e justificada. Gateway escala horizontalmente sem estado; frota isola o recurso global de capacidade; pedidos continua dono do ciclo de vida e do cálculo. Não fragmentamos mais do que o necessário. |
| D15 | **RabbitMQ** como broker | Kafka | Fila de trabalho com ack por mensagem, reentrega e DLQ. Kafka seria overkill. | **Aceita** | Atende exatamente o que a rubrica pede (broker + garantias de não perda). A complexidade do Kafka não compensaria no volume e no prazo. |
| D16 | Eventos pelo broker; comandos que precisam de sim/não por HTTP | tudo pelo broker; gRPC | Confirmar e redespachar precisam de 200/409 imediato. HTTP reaproveita o que já existia. | **Aceita** | Faz sentido. Resposta imediata é requisito do domínio (entregador precisa saber na hora se pode confirmar). HTTP manteve o código mais simples. |
| D17 | Filas **quorum** + `x-delivery-limit` 5 + fila de mortas | filas clássicas; descartar com erro | Duráveis, contam entregas e são o tipo replicado. | **Aceita** | Quorum garante replicação real. Limite de 5 evita loop infinito. DLQ permite inspeção em vez de perda silenciosa. |
| D18 | **Publisher confirms** e gateway só responde 202 depois da confirmação | publicar sem confirmação | Sem confirmação um 202 podia ser dado a mensagem que nunca chegou. | **Aceita** | Essencial para não perder notificação. O custo de latência é aceitável em troca da garantia. |
| D19 | **Id determinístico** `notif_<impressão digital>` e `ped_<impressão digital>` | uuid aleatório; gateway consultar Pedidos | Qualquer réplica gera o mesmo id sem coordenação. | **Aceita** | Resolve deduplicação entre réplicas do gateway sem estado compartilhado. Continua a ideia da impressão digital da Entrega 1. |
| D20 | “Caixa de saída” simplificada (marca “não anunciado” + varredura) | lançar erro e devolver; tabela outbox | Sem banco nesta etapa. Marca + varredura cobre queda do broker entre gravar e publicar. | **Aceita** | Solução simples e suficiente. Na subida o serviço republica o que ficou pendente. |
| D21 | **Versão** em cada atribuição; cópia em Pedidos só aceita versão maior | aplicar na ordem de chegada | Com 2 consumidores eventos podem chegar fora de ordem. | **Aceita** | Necessário. Sem versão a cópia podia regredir. O contador `eventos_obsoletos_descartados` mostrou que o caso acontece. |
| D22 | Confirmação de entrega **pergunta à Frota** (dona) em vez de confiar na cópia | Pedidos decidir pela cópia | Cópia pode estar defasada logo após redespacho. | **Aceita** | Correto. Quem decide “quem é o responsável agora” é a Frota. Pedidos só registra depois da resposta. |
| D23 | Frota com **um único lock** | locks por entregador | Decisões em microssegundos, sem I/O sob lock. | **Aceita** | Como a Frota é um único dono da capacidade, o lock único é simples e seguro. O paralelismo entre restaurantes ficou em Pedidos. |
| D24 | **2 réplicas do gateway + nginx** | 1 gateway | Mostra que o gateway não tem estado e prepara failover. | **Aceita** | Demonstra escalabilidade horizontal e failover de forma concreta. O nginx faz a troca automática. |
| D25 | **Auditoria distribuída** com espera de quiescência (duas fotos iguais em 300 ms) | auditar cada serviço isolado | Única forma de provar que Pedidos e Frota concordam. | **Aceita** | Essencial para o item de consistência. A espera evita falso positivo com mensagem em trânsito. |
| D26 | **Broker em memória** para os testes automatizados | testes só com Docker | Suíte continua rodando sem instalar nada. | **Aceita** | Mantém os testes rápidos e locais. O RabbitMQ real é exercitado no CI e nas demos. |
| D27 | `ServicoPedidos` **herda** de `Nucleo` | reescrever do zero; refatorar nucleo.py | Reaproveita código já testado sem quebrar as âncoras de mutação. | **Aceita** | Boa decisão de reuso. Os 50 testes da Entrega 1 continuaram passando e as mutações seguiram válidas. |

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
| P4 | Informei à IA que enviaria os requisitos que ainda precisavam ser implementados para dar continuidade ao projeto. | Antes de seguir para a próxima etapa, a IA identificou que as alterações da Milestone 2 ainda estavam no ambiente local e sugeriu fazer um commit separado. |
| P5 | Enviei novamente o enunciado da Entrega 2, junto com os oito critérios de avaliação. | A IA deu continuidade ao projeto, implementando os itens 3 a 6 e a parte de segurança. Ao longo do processo, cada parte foi testada utilizando o Docker para verificar seu funcionamento. Também foram elaborados os relatórios (documentos 09 e 10) e o roteiro da apresentação. |


### Decisões propostas pela IA

| # | Proposta da IA | Alternativas consideradas | Justificativa dada pela IA | Decisão da equipe | Justificativa da equipe |
|---|---|---|---|---|---|
| D28 | Tarefa paralela = **recálculo das horas limite** quando o trânsito muda | paralelizar a ingestão; paralelizar entre containers por uma fila de trabalho | É CPU puro (simula o trajeto minuto a minuto × todas as janelas), roda sobre TODOS os pedidos em aberto e a função já era pura desde a Entrega 1. A ingestão é dominada por I/O (broker, disco) | **Aceita** | Escolha correta. A ingestão é limitada por I/O; o recálculo é o ponto de ganho real de CPU. |
| D29 | **Processos** (`ProcessPoolExecutor`), não threads | threads; workers em outros containers | O GIL impede ganho com threads em código CPU. Processos no mesmo container evitam rede e serialização extra para um trabalho de segundos | **Aceita** | Necessário. Com threads não haveria speedup mensurável. |
| D30 | `forkserver` em vez de `fork` | `fork` (padrão no Linux até o Python 3.13) | O processo de pedidos tem várias threads com locks em uso (pika, HTTP, núcleo); `fork` copiaria um lock travado para o filho | **Aceita** | Evita deadlock no filho. Testado e estável. |
| D31 | Recálculo em 3 fases (coleta sob locks → cálculo sem locks → aplicação sob locks), segurando a leitura do trânsito o tempo todo | calcular com os locks em mãos (como na Entrega 1) | Só a fase do meio paraleliza; as outras duas medem e explicam o limite (Amdahl) | **Aceita** | Estrutura clara e permitiu medir onde está o gargalo (gravação no SQLite). |
| D32 | **SQLite por serviço, gravado antes do ack** | réplica ativa de pedidos/frota; Postgres compartilhado; reconstruir o estado relendo o broker | Garante "não perde nada" com uma dependência só da biblioteca padrão. Réplica ativa exigiria eleição de líder e particionamento, fora do prazo | **Aceita** | Simples e suficiente para a entrega. Persistência antes do ack é a ordem correta. |
| D33 | Coluna `rev` no SQLite + repositório como **folha** na hierarquia de locks | gravar fora dos locks | Gravação velha nunca sobrescreve nova; repositório-folha impede deadlock (E28) | **Aceita** | Resolve o risco de sobrescrita e o deadlock identificado em E28. |
| D34 | **Cluster RabbitMQ de 3 nós** com filas quorum e reconciliação contínua de réplicas | 1 nó (Milestone 2); espelhamento clássico (removido no RabbitMQ 4) | Replicação de verdade (Raft) para a AV2 ("replicação configurada") e para derrubar um nó na demo | **Aceita** | Atende o requisito de tolerância a falha do broker e permite a demo de queda do líder. |
| D35 | Cliente AMQP com **lista de nós** e rodízio a cada conexão | balanceador TCP na frente do broker | Failover sem mais um componente; cada serviço começa num nó diferente | **Aceita** | Solução leve e funcional. Cada serviço começa em um nó diferente. |
| D36 | "Crash" na demo = **SIGKILL no processo dentro do container** + `init: true` | `docker kill`; `docker stop` | `docker kill` não dispara o restart automático (testado, E30); o crash é o cenário real | **Aceita** | Testado (E30). É o cenário real de crash de processo. |
| D37 | Modelo de consistência: **forte no dono, eventual com versão nas cópias** | forte em tudo (2PC); eventual em tudo | doc 10, 10.1 | **Aceita** | Modelo adequado ao domínio. Evita 2PC e ainda garante que não há regressão. |
| D38 | Token interno (`X-Rota-Token`) + token de admin + limite de taxa + CSP no nginx + containers só-leitura | mTLS; usuário por serviço no RabbitMQ | Práticas básicas com custo baixo e testáveis; o que ficou de fora está listado no doc 10 | **Aceita** | Suficiente para a “segurança básica” pedida. O que ficou de fora está documentado. |
| D39 | Benchmark com cliente **dentro da rede Docker** e estado zerado por rodada | rodar a carga do Windows | O encaminhamento de portas do Docker Desktop e o `TIME_WAIT` do Windows distorcem o número (doc 04, 4.4) | **Aceita** | Metodologia correta. Os números ficaram comparáveis e reprodutíveis. |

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

Fiquei responsável principalmente pela **divisão dos serviços e pelo entendimento do fluxo distribuído** (doc 07, seções 7.3–7.4 e `gateway.py`).

Revisei com a IA por que a frota deveria ser um serviço separado e por que o gateway não deve ter estado. A justificativa de “dono diferente do dado” ficou clara: a capacidade do entregador é global e não pode ser particionada junto com os pedidos por restaurante. O gateway só valida e publica; se pedidos ou frota estiverem fora, o webhook continua sendo aceito.

Também revisei o fluxo de ingestão até a atribuição e o fluxo de confirmação (que pergunta à frota). Confirmei que o id determinístico baseado na impressão digital permite que qualquer réplica do gateway trate a mesma notificação sem coordenação.

Prompts principais que usei/revisei nessa frente:
- “Por que a frota precisa ser um serviço separado de pedidos?”
- “O que acontece com um webhook se o serviço de pedidos estiver fora?”
- “Como o gateway garante que duas réplicas não criem pedidos duplicados para a mesma notificação?”
- “Revise o fluxo de confirmação: por que ele precisa ir até a frota em vez de usar a cópia local?”

Entendi de primeira a separação de responsabilidades. O ponto que precisei confirmar melhor foi a diferença entre eventos (broker) e comandos síncronos (HTTP). Depois de ler o doc 07.5 ficou claro o critério: se precisa de sim/não imediato, vai por HTTP.

### Caio Leimig

Fiquei responsável pela **infraestrutura de orquestração** (`docker-compose.yml`, `Dockerfile`, `deploy/nginx.conf` e o job do CI).

Revisei como o compose garante a ordem de subida (healthchecks dos 3 nós do RabbitMQ antes dos serviços) e o papel do `depends_on: … restart: true` no balanceador (E23). Também conferi por que os painéis do RabbitMQ escutam só em `127.0.0.1` e por que os containers rodam com `read_only: true` e `init: true`.

Pontos que revisei com a IA:
- “O que o `restart: true` no depends_on do nginx resolve?”
- “Por que o painel do RabbitMQ só escuta em 127.0.0.1?”
- “Como o compose decide a ordem de subida dos 9 containers?”
- “Por que usamos `init: true` e SIGKILL na demo de falhas em vez de `docker kill`?”

A parte do `init: true` + crash real (E30) não era óbvia de início. Depois de ver o teste isolado que mostrou `RestartCount=0` com `docker kill`, a escolha fez sentido.

### Fernando Soares

Fiquei responsável pela **mensageria e pelas garantias de não perda** (`barramento.py`, `mensagens.py` e doc 07 seção 7.6).

Revisei o momento do ack (depois de gravar no SQLite), o uso de prefetch, o comportamento da DLQ e a reconexão automática. Também confirmei como a versão monotônica evita regressão da cópia em pedidos quando há dois consumidores.

Prompts/revisões principais:
- “Quando exatamente a mensagem recebe ack?”
- “O que é prefetch e por que a demo mostrou fila zero mesmo com mensagens ‘acumuladas’? (E20)”
- “O que leva uma mensagem para a fila `rota.mortas`?”
- “Como a versão da atribuição impede que a cópia em pedidos regrida?”

O caso do prefetch (E20) me confundiu na primeira execução da demo. Depois de entender que as mensagens já estavam entregues sem ack, o comportamento ficou correto. A ordem “grava → publica → ack” é a que garante que não se perde nem se duplica permanentemente.

### Ramsés Cordeiro

Fiquei responsável pelos **serviços de pedidos e frota, pela auditoria distribuída e pelas demos** (`pedidos.py`, `frota.py`, doc 07 seção 7.7 e scripts de demo).

Revisei por que a confirmação pergunta à frota, para que serve a versão da atribuição, como funciona a “caixa de saída” e como a auditoria espera a quiescência antes de comparar Pedidos × Frota. Também acompanhei as demos de consistência e de falhas, verificando os logs de recuperação.

Pontos revisados:
- “Por que a confirmação de entrega precisa consultar a frota em vez de usar a cópia local?”
- “Para que serve a versão na atribuição?”
- “O que é a caixa de saída e quando ela republica?”
- “Como a auditoria garante que não está vendo uma mensagem ainda em trânsito?”
- “Na demo de falhas, o que prova que nada foi perdido depois de derrubar pedidos, frota e um nó do RabbitMQ?”

A parte da auditoria com duas fotos iguais em 300 ms não era óbvia. Depois de ver que ela evita falso positivo com mensagem em trânsito, a escolha ficou clara. Nas demos, o resultado final (aceitas = pedidos novos e auditoria ok) confirmou que as garantias se mantêm sob falha.
