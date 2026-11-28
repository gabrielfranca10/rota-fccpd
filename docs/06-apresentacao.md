# 6. Apresentação (10 minutos) e perguntas prováveis

> Critério da rubrica: **Oral Presentation and Team Collaboration** — todos falam, todos respondem.
>
> **A seção 6.0 é o roteiro da ENTREGA FINAL (30/11).** As seções 6.1 a 6.3 são da Entrega 1 e
> continuam valendo para as perguntas sobre concorrência local.

## 6.0 Entrega final: roteiro de 10 minutos com demonstração ao vivo

**Antes de entrar na sala (15 min antes):**
```bash
docker compose down -v && docker compose up -d --build --wait     # estado limpo, 9 containers
# abrir http://localhost:8080 (dashboard) e http://localhost:15672 (RabbitMQ) lado a lado
```
Deixem um terminal grande e o dashboard visível o tempo todo: o quadro **Serviços** mostra cada nó
ficando vermelho e voltando durante a demo de falhas.

| Tempo | Quem | Bloco | O que mostrar / falar | Rubrica |
|---|---|---|---|---|
| 0:00–1:00 | **Gabriel** | Problema e o que mudou | rota em uma frase; da Entrega 1 (um processo) para 9 containers; o que cada parte faz | 1 |
| 1:00–2:30 | **Gabriel** | Arquitetura | diagrama do doc 07: por que gateway, pedidos e frota são separados (dono do dado, escala, falha isolada) e o que **não** separamos | 1 |
| 2:30–4:00 | **Fernando** | Mensageria | `python scripts/demo_distribuida.py --passos 23` (fluxo ponta a ponta, duplicata pelos 2 gateways); explicar ack depois de gravar, publisher confirm, prefetch, fila de mortas | 2 |
| 4:00–5:15 | **Ramsés** | Consistência | `python scripts/demo_consistencia.py --direto`: a disputa pela última vaga (1×200, 9×409) e o pedido disputado; modelo "forte no dono, eventual com versão na cópia" | 5 |
| 5:15–7:15 | **Ramsés** | Falhas ao vivo | `python scripts/demo_falhas.py --direto` (≈3 min): derruba gateway, pedidos, frota e o nó líder do RabbitMQ **com carga rodando**; mostrar o painel e o resultado "nada perdido, nada duplicado"; apontar o arquivo de logs em `docs/evidencias/` | 6 |
| 7:15–9:00 | **Caio** | Paralelismo e benchmark | gráfico `docs/bench/speedup.svg` (5,1x com 8 processos, platô depois dos 8 núcleos físicos); fases do recálculo (Amdahl); tabela single-node × distribuído e **onde está o gargalo** (doc 09) | 3, 4 |
| 9:00–10:00 | **Caio → Gabriel** | Segurança, IA e fechamento | tokens, só-leitura, rate limit (doc 10.6); como a IA foi usada e o que a equipe revisou (doc 08) | IA |

**Plano B** se algo falhar ao vivo: a saída completa das três demos está em `docs/evidencias/` e os
números do benchmark em `docs/bench/RESULTADOS.md`. Mostrem o arquivo, sem pânico.

**A ordem importa:** a demo de consistência precisa da frota com vagas, e a de falhas a enche de pedidos; por isso consistência vem antes.

**Ensaiar ao menos uma vez inteira com o cronômetro.** A demo de falhas é a mais longa; se
apertar, rodem só os passos de pedidos e do nó do RabbitMQ.

### Perguntas prováveis da banca (entrega final)

**Por que o recálculo com 16 processos não é 16x mais rápido?**
A máquina tem 8 núcleos físicos; de 8 para 16 só entram os "irmãos" de hyperthreading, que dividem o mesmo núcleo. Além disso há custo fixo de mandar o lote para outro processo (pickle + IPC) e, no serviço, as fases de coleta e aplicação são sequenciais (lei de Amdahl). Os números estão no doc 09.

**Por que processos e não threads, se a Entrega 1 inteira era com threads?**
Na Entrega 1 o trabalho era esperar (rede, locks), e threads servem para sobrepor espera. O recálculo é CPU puro, e o GIL deixa uma thread por vez executar Python. Com processos, cada um tem o próprio interpretador e o próprio GIL.

**O sistema distribuído é mais lento que o single-node. Então para que distribuir?**
Para durabilidade, isolamento de falhas e escala horizontal, não para vazão num notebook. Cada notificação agora é gravada em disco em 2 de 3 nós antes do 202. O benchmark mostra onde está o gargalo (doc 09) e o que mudaria (mais consumidores, partição de pedidos por restaurante).

**Se o serviço de pedidos morrer no meio de uma mensagem, ela se perde ou duplica?**
Nenhum dos dois. Gravamos no SQLite antes do ack. Se morrer antes de gravar, a mensagem não teve ack e volta; se morrer depois, volta também, mas a impressão digital reconhece que já existe.

**Qual é o modelo de consistência?**
Forte no dono de cada dado (pedidos para notificações e prazos, frota para quem leva o quê e a capacidade) e eventual com versão nas cópias. Decisões irreversíveis são fortes; o que é exibido pode ficar milissegundos atrasado, mas nunca regride (doc 10).

**E se dois nós do RabbitMQ caírem?**
As filas ficam sem maioria e param. O gateway passa a responder 503 + `Retry-After`: preferimos não aceitar a não aceitar e perder. Nada que já foi confirmado se perde.

**O que acontece durante os segundos em que pedidos está reiniciando?**
A ingestão continua (só depende do broker); as consultas e confirmações daquele serviço respondem 503 com "tente novamente". É a limitação conhecida de ter uma instância só (doc 10, 10.3).

**Como a IA foi usada nesta etapa?**
Pelo doc 08: os prompts, as decisões D14 a D39 com o que a equipe aceitou ou mudou, e os erros E19 a E32. Cada integrante defende a parte do código que revisou (8.7).

## 6.1 Roteiro com divisão (ajustem os nomes se quiserem trocar blocos)

| Tempo | Quem | Bloco | Pontos obrigatórios |
|---|---|---|---|
| 0:00–1:30 | **Gabriel França** | Problema e escopo | rota; pedido atrasado = nota baixa e reputação; notificações em rajada, duplicadas, trânsito que muda; o que entra e o que não entra na Entrega 1 |
| 1:30–3:30 | **Caio Leimig** | Arquitetura | diagrama do doc 01; as 7 famílias de threads; por que Python/threads/stdlib; como evolui para gRPC e serviços |
| 3:30–6:00 | **Fernando Soares** | Concorrência | R1 (tabela da corrida) + `demo_corrida.py`; R5 capacidade do entregador; R6 deadlock + `demo_deadlock.py`; hierarquia de locks |
| 6:00–8:00 | **Ramsés Cordeiro** | Protocolo + demo ao vivo | REST/JSON, 202 + consulta, idempotência, formato de erro; `scripts/demo.py` passos 1–4; dashboard ao vivo |
| 8:00–9:30 | **Ramsés → Gabriel** | Prova sob carga | `scripts/carga.py`: req/s, zero erros, auditoria `ok` com oráculo, o que os 409 e os "aguardando entregador" significam |
| 9:30–10:00 | **Gabriel França** | IA e próximos passos | como a IA foi usada, o que revisaram/rejeitaram; roadmap |

## 6.2 Roteiro da demo (ensaiar antes!)

Terminal 1:
```bash
python -m rota --relogio-simulado 2026-09-21T11:00
```
Abra `http://127.0.0.1:8080` no navegador — deixe o dashboard visível durante toda a apresentação.

Terminal 2:
```bash
python scripts/demo_corrida.py      # pedidos duplicados sem lock x 1 com lock
python scripts/demo_deadlock.py     # trava x não trava
python scripts/demo.py              # Enter a cada passo — acompanhe pelo dashboard
python scripts/carga.py             # ~5 mil requisições + auditoria
```
**Plano B:** se algo falhar ao vivo, mostrem a saída gravada no doc 04 (tirem prints no ensaio).

**Cuidado com o `carga.py` no Windows:** rodem **uma vez**, com o servidor recém-iniciado. Repetir várias vezes em sequência esgota as portas efêmeras (sockets em `TIME_WAIT`) e o `req/s` cai para menos da metade, sem que nada esteja errado no servidor (doc 04, seção 4.4). Se precisarem repetir, esperem alguns minutos.

## 6.3 Perguntas prováveis e respostas

**1. Por que usar lock se o Python tem GIL?**
O GIL protege o interpretador, não a lógica do programa. A troca de thread pode ocorrer entre "verificar" e "agir"; a `demo_corrida.py` mostra dezenas de pedidos duplicados em Python puro.

**2. Onde exatamente pode haver deadlock no sistema?**
Onde uma thread segura um lock e pede outro: redespacho (duas agendas), ingestão (restaurante → entregador → índice) e auditoria (todos). Evitamos com uma hierarquia fixa e, entre locks do mesmo nível, ordem por id. Quebramos a condição de espera circular de Coffman.

**3. Por que não usar um único lock global?**
Seria correto, mas serializaria operações de restaurantes diferentes. Com lock por restaurante, restaurantes distintos andam em paralelo e o restaurante vira a unidade de particionamento da versão distribuída.

**4. Por que não um lock por pedido?**
Várias invariantes são do restaurante (lista de pedidos, vínculo). Lock por pedido exigiria pegar vários locks por operação — mais chance de erro sem ganho real.

**5. O que acontece se o trânsito mudar enquanto um pedido está sendo calculado?**
O worker segura a leitura do RWLock do cálculo até gravar. A troca pega a escrita e espera. Todo pedido antigo já está gravado quando o recálculo começa; todo pedido novo já usa a versão nova. A auditoria prova comparando com o recálculo sequencial.

**6. O escritor do trânsito pode esperar para sempre?**
Não: nosso RWLock dá preferência a escritor — com escritor esperando, novos leitores aguardam.

**7. Como garantem que um entregador nunca recebe pedido além da capacidade?**
O ranking de "quem tem menos pedidos" é feito sem lock (só pra ordenar candidatos — pode estar levemente desatualizado). A decisão real — checar `len(agenda) < capacidade` e inserir — acontece sob o lock daquele entregador especificamente, e a função nunca segura dois locks de entregador ao mesmo tempo nesse caminho. Se o candidato encheu entre o ranking e a checagem, ela tenta o próximo. A auditoria confere `len(agenda) <= capacidade` pra todo entregador.

**8. O que acontece com um pedido se nenhum entregador tem vaga?**
Ele entra numa fila de espera (`_aguardando`) e um alerta é emitido. Quando alguém confirma uma entrega e libera vaga, o despacho atribui a vaga ao pedido em espera **mais urgente** (menor hora limite, e não o primeiro da fila); o monitor também acorda o despacho periodicamente como rede de segurança, então nenhum pedido fica esquecido.

**9. E se chegarem mais notificações do que o sistema processa?**
Fila limitada a 1000. Cheia → `503` com `Retry-After: 1`; a notificação rejeitada não é registrada, então o reenvio funciona. Não bloqueamos a thread HTTP nem crescemos a memória sem limite.

**10. Por que 202 e não 201?**
201 diz "criei o recurso". Aqui só aceitamos; o pedido é calculado depois por um worker. O cliente acompanha pelo `GET /notificacoes/{id}`.

**11. Como garantem que a mesma notificação não gera dois pedidos?**
Impressão digital SHA-256 do conteúdo normalizado; verificar e inserir na mesma seção crítica; a auditoria confere 1:1.

**12. Um entregador confirma a entrega depois da hora limite. O que acontece?**
A confirmação **sempre** é aceita — uma entrega atrasada ainda é uma entrega. O campo `entregue_atrasado` é decidido no instante em que o lock do restaurante é obtido durante a confirmação: esse é o ponto de linearização.

**13. Como sabem que não há bugs de concorrência?**
Quatro camadas: testes de estresse com `Barrier`; testes de mutação (introduzimos os bugs e os testes falharam — inclusive um caso em que o primeiro teste de deadlock não detectava o bug até corrigirmos o próprio teste, ver doc 05); auditoria de invariantes; teste de carga terminando em auditoria com oráculo.

**14. Por que HTTP/1.0 sem keep-alive?**
Com pool limitado, uma conexão parada seguraria uma thread. Fechando por resposta, a thread só fica ocupada durante o atendimento.

**15. Como o desligamento evita perder notificações?**
Para o accept, espera requisições em curso, marca "não aceitando" sob o mesmo lock do enfileiramento e coloca pílulas de veneno no fim da fila de ingestão (FIFO: todo trabalho aceito é processado antes) e só depois que a ingestão termina manda as pílulas do despacho e do recálculo, porque a ingestão ainda gera trabalho para eles.

**16. O que muda quando for distribuído?**
Fila vira durável; ingestão vira *at-least-once* com consumidor idempotente (a impressão digital já resolve); restaurante vira partição com nó dono; `calcular_hora_limite` vira RPC gRPC; alertas viram stream `AcompanharPedidosEmRisco`.

**17. Por que o cálculo da hora limite é uma função pura?**
Não toca em estado compartilhado: pode rodar em qualquer thread sem lock, é trivial de testar e vira um RPC sem mudanças.

**18. Qual a diferença entre `PICO` e `BLOQUEIO`?**
Pico: o trajeto fica mais lento (fator de velocidade reduzido), mas o entregador continua andando. Bloqueio: a via está interditada, o avanço para completamente até a janela acabar, e a saída do pedido espera a via liberar.

**19. Os 409 do teste de carga são erros?**
Não. Um redespacho pediu um entregador que, entre o pedido chegar e a decisão ser tomada, já tinha ficado no limite de capacidade. O sistema detecta o estado mudado e recusa: é a concorrência sendo tratada corretamente.

**20. O sistema desacelera quando o volume cresce?**
A ingestão não: ficou entre ~4 000 e ~5 800 notificações/s de 10 mil a 80 mil pedidos (medido sem HTTP). O que cresce, de forma linear, é o que percorre o estado inteiro: a volta do monitor, a listagem do dashboard, as estatísticas e a auditoria. Na escala da demonstração são dezenas de milissegundos; para escalar mais, o monitor viraria uma fila de prazos ordenada. O `req/s` por HTTP varia entre execuções no Windows por causa das portas efêmeras (`TIME_WAIT`), não do servidor.

**21. Onde a IA ajudou e o que vocês mudaram?**
Responder com o doc 05 — com as decisões que **vocês** registraram.
