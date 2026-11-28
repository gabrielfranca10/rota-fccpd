"""Roteiro da demonstração da Entrega 2 (sistema distribuído). Suba antes com:
    docker compose up -d --build
e rode, da raiz do repositório:
    python scripts/demo_distribuida.py            # Enter a cada passo
    python scripts/demo_distribuida.py --direto   # sem pausas (ensaio / CI)

Passos: 1) nós e balanceador  2) fluxo ponta a ponta  3) notificação duplicada
4) consumidor parado: mensagens esperam na fila  5) cluster do broker reiniciado: nada se perde
6) mensagem inválida vai para a fila de mortas  7) auditoria cruzada entre os serviços

Os passos 4 a 6 usam `docker compose pause/stop/start/exec`: rode na máquina onde o compose está.
"""
import argparse
import http.client
import json
import os
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

ap = argparse.ArgumentParser()
ap.add_argument("--porta", type=int, default=int(os.environ.get("ROTA_PORTA_HOST") or 8080))
ap.add_argument("--direto", action="store_true", help="não espera Enter entre os passos")
ap.add_argument("--passos", default="1234567", help="quais passos rodar, ex.: 1237")
A = ap.parse_args()


def req(metodo, caminho, corpo=None, tentativas=1):
    for t in range(tentativas):
        try:
            c = http.client.HTTPConnection("127.0.0.1", A.porta, timeout=30)
            c.request(metodo, caminho, body=json.dumps(corpo) if corpo is not None else None,
                      headers={"Content-Type": "application/json"})
            r = c.getresponse()
            dados = r.read()
            c.close()
            return r.status, (json.loads(dados) if dados else None), r.getheader("X-Rota-Servico")
        except OSError:
            if t == tentativas - 1:
                raise
            time.sleep(1)


def compose(*args):
    subprocess.run(["docker", "compose", *args], check=True, capture_output=True)


def passo(titulo):
    print(f"\n\033[1m▶ {titulo}\033[0m", end="")
    if A.direto:
        print()
    else:
        input("  [Enter]")


def esperar(condicao, timeout=60, rotulo="condição"):
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        try:
            if condicao():
                return True
        except (OSError, KeyError, TypeError):
            pass
        time.sleep(0.25)
    sys.exit(f"   ✗ tempo esgotado esperando: {rotulo}")


def metricas():
    return req("GET", "/api/v1/metricas")[1]


def parado():
    return metricas()["ocioso"]


def notif(i, preparo=15):
    return {"restaurante_id": f"rest-{i % 20:04d}", "numero_pedido": f"IFOOD-{i:06d}", "plataforma": "IFOOD",
            "hora_notificacao": "2026-09-21T11:00:00-03:00", "distancia_km": 4.0,
            "descricao": f"Pedido demo {i}. Tempo estimado de preparo: {preparo} minutos."}


def filas(m):
    return ", ".join(f"{k}={v}" for k, v in m["filas"].items())


def main():
    try:
        req("GET", "/health")
    except OSError:
        sys.exit(f"Nada respondendo em 127.0.0.1:{A.porta}. Suba antes: docker compose up -d --build")
    base = int(time.time()) % 100000 * 10        # números de pedido diferentes a cada execução
    if "2" in A.passos and metricas()["pedidos_aguardando_entregador"]:
        sys.exit("A frota já está cheia (há pedidos esperando entregador), então o passo 2 não teria vaga "
                 "para mostrar a atribuição e o redespacho.\nRode a demo com o sistema recém-iniciado: "
                 "docker compose down -v && docker compose up -d --wait")

    if "1" in A.passos:
        passo("1. Os nós: balanceador -> 2 gateways -> pedidos / frota, ligados pelo RabbitMQ")
        for s in metricas()["servicos"]:
            print(f"   {'✓' if s['ok'] else '✗'} {s['nome']:<10} {s['papel']}")
        quem = [req("GET", "/health")[2] for _ in range(6)]
        print(f"   6 requisições seguidas foram atendidas por: {', '.join(quem)}  (round-robin do nginx)")

    if "2" in A.passos:
        passo("2. Webhook do iFood chega: o gateway publica no broker e responde 202 sem esperar")
        s, n, gw = req("POST", "/api/v1/notificacoes", notif(base + 1))
        print(f"   HTTP {s} de {gw}: {n['notificacao_id']} status={n['status']}")
        esperar(lambda: req("GET", f"/api/v1/notificacoes/{n['notificacao_id']}")[1].get("pedido_id"),
                rotulo="pedido criado")
        pid = req("GET", f"/api/v1/notificacoes/{n['notificacao_id']}")[1]["pedido_id"]
        esperar(lambda: req("GET", f"/api/v1/pedidos/{pid}")[1]["entregador_responsavel_id"], rotulo="atribuição")
        p = req("GET", f"/api/v1/pedidos/{pid}")[1]
        print(f"   pedidos criou {pid} (limite {p['hora_limite_entrega']}) e anunciou em pedido.criado")
        print(f"   frota escolheu {p['entregador_responsavel_id']} e respondeu em pedido.atribuido "
              f"(versão {p['versao_atribuicao']})")
        destino = "ent-duda" if p["entregador_responsavel_id"] != "ent-duda" else "ent-marcia"
        s, p, _ = req("POST", f"/api/v1/pedidos/{pid}/redespacho", {"entregador_destino": destino})
        print(f"   redespacho (comando síncrono na frota): HTTP {s} -> {p['entregador_responsavel_id']} "
              f"v{p['versao_atribuicao']}")
        s, p, _ = req("POST", f"/api/v1/pedidos/{pid}/entrega",
                      {"entregador_id": destino, "codigo_confirmacao": "FOTO-DEMO"})
        print(f"   confirmação (pedidos pergunta à frota): HTTP {s} -> {p['status']} em {p['entregue_em']}")

    if "3" in A.passos:
        passo("3. O iFood reenvia a MESMA notificação (retry do webhook) por outra réplica")
        corpo = notif(base + 2)
        r1 = req("POST", "/api/v1/notificacoes", corpo)
        r2 = req("POST", "/api/v1/notificacoes", corpo)
        print(f"   1º envio: {r1[2]} -> {r1[1]['notificacao_id']}")
        print(f"   2º envio: {r2[2]} -> {r2[1]['notificacao_id']}  (mesmo id: derivado do conteúdo)")
        esperar(lambda: req("GET", f"/api/v1/notificacoes/{r1[1]['notificacao_id']}")[1]
                .get("duplicatas_recebidas") == 1, rotulo="duplicata contabilizada")
        print("   pedidos consumiu as duas mensagens: 1 pedido, duplicatas_recebidas=1")

    if "4" in A.passos:
        passo("4. Consumidor parado: 'docker compose pause frota' e chegam 50 pedidos")
        esperar(parado, rotulo="sistema parado")
        compose("pause", "frota")
        try:
            for i in range(50):
                assert req("POST", "/api/v1/notificacoes", notif(base + 100 + i))[0] == 202
            esperar(lambda: metricas()["filas"]["frota.pedidos"] >= 25, rotulo="eventos acumulando")
            m = metricas()
            print("   gateway seguiu aceitando (50x 202) e pedidos criou os pedidos; os eventos para a frota:")
            print(f"   filas: {filas(m)}")
            print("   (as outras ~20 já foram entregues à frota pausada e estão SEM ack: 2 consumidores x "
                  "prefetch 10. Se ela morresse agora, voltariam para a fila)")
            print(f"   painel: frota {'fora' if not next(s for s in m['servicos'] if s['nome'] == 'frota')['ok'] else 'ok'}")
        finally:
            compose("unpause", "frota")
        esperar(parado, rotulo="fila drenada")
        m = metricas()
        print(f"   'docker compose unpause frota': filas: {filas(m)}")
        print(f"   pedidos sem entregador agora: {m['detalhes']['pedidos']['pedidos_sem_entregador']} "
              f"(os que sobraram esperam vaga: capacidade da frota = {m['detalhes']['frota']['capacidade_total']})")

    if "5" in A.passos:
        passo("5. O cluster do broker INTEIRO (3 nós) reiniciado com 60 notificações não processadas")
        esperar(parado, rotulo="sistema parado")
        antes = metricas()["pedidos"]
        compose("pause", "pedidos")
        try:
            for i in range(60):
                assert req("POST", "/api/v1/notificacoes", notif(base + 200 + i))[0] == 202
            esperar(lambda: metricas()["filas"]["pedidos.notificacoes"] >= 15, rotulo="mensagens na fila")
            print(f"   prontas na fila antes de derrubar o broker: {metricas()['filas']['pedidos.notificacoes']} "
                  "(as outras ~40 estão no prefetch do consumidor pausado, sem ack)")
            compose("stop", "rabbitmq-1", "rabbitmq-2", "rabbitmq-3")
            s, e, gw = req("POST", "/api/v1/notificacoes", notif(base + 299))
            print(f"   broker parado -> nova notificação: HTTP {s} ({e['erro']['codigo']}) de {gw}; "
                  "o cliente reenvia depois")
            compose("start", "rabbitmq-1", "rabbitmq-2", "rabbitmq-3")
            esperar(lambda: metricas()["filas"]["pedidos.notificacoes"] is not None, timeout=240,
                    rotulo="broker de volta")
            print(f"   broker voltou; mensagens na fila: {metricas()['filas']['pedidos.notificacoes']} "
                  "(fila quorum durável: as sem ack também voltaram)")
        finally:
            compose("unpause", "pedidos")
        esperar(lambda: req("POST", "/api/v1/notificacoes", notif(base + 299))[0] == 202, rotulo="reenvio aceito")
        esperar(lambda: metricas()["pedidos"] == antes + 61, timeout=180, rotulo="61 pedidos novos")
        print(f"   pedidos reconectou sozinho e processou tudo: {antes} -> {metricas()['pedidos']} pedidos (+61)")
        esperar(parado, timeout=180, rotulo="frota reconectar e consumir os eventos")
        print(f"   frota também reconectou (espera crescente, até 10 s) e consumiu os eventos: {filas(metricas())}")

    if "6" in A.passos:
        passo("6. Um produtor com defeito publica lixo na fila: vai para rota.mortas, nada quebra")
        script = ("import os,pika;c=pika.BlockingConnection(pika.URLParameters(os.environ['ROTA_AMQP_URL'].split(',')[0]));"
                  "ch=c.channel();ch.basic_publish('rota.eventos','notificacao.recebida',b'isto nao e json');c.close()")
        compose("exec", "-T", "pedidos", "python", "-c", script)
        esperar(lambda: metricas()["mensagens_mortas"] >= 1, rotulo="mensagem na fila de mortas")
        print(f"   filas: {filas(metricas())}  (inspecione em http://localhost:15672)")

    if "7" in A.passos:
        passo("7. Auditoria: invariantes de cada serviço + Pedidos e Frota concordam sobre cada pedido")
        a = req("GET", "/api/v1/auditoria")[1]
        print(f"   ok={a['ok']} verificação cruzada={a['verificacao_cruzada']} oráculo={a['oraculo_executado']} "
              f"pedidos={a['pedidos']} em aberto={a['pedidos_em_aberto']} violações={a['violacoes'][:3]}")
        if not a["ok"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
