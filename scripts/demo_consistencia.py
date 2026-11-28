"""Demonstração do item 5 (consistência): atualizações SIMULTÂNEAS sobre o mesmo dado, mandadas
pelas duas réplicas do gateway ao mesmo tempo, e o sistema terminando consistente.

    docker compose up -d --wait
    python scripts/demo_consistencia.py [--porta 8080] [--direto]

Cenários:
  1. a mesma notificação 40 vezes ao mesmo tempo           -> 1 pedido só
  2. 10 redespachos disputando a ÚNICA vaga de um entregador -> exatamente 1 leva
  3. o mesmo pedido: 8 redespachos + 4 confirmações juntos   -> um vencedor por vez, versão final
                                                              igual em Pedidos e na Frota
  4. auditoria cruzada: Pedidos x Frota, pedido a pedido
O modelo (forte no dono, eventual na cópia, versão monotônica) está no doc 10.
"""
import argparse
import http.client
import json
import os
import sys
import threading
import time

sys.stdout.reconfigure(encoding="utf-8")
ap = argparse.ArgumentParser()
ap.add_argument("--porta", type=int, default=int(os.environ.get("ROTA_PORTA_HOST") or 8080))
ap.add_argument("--direto", action="store_true")
A = ap.parse_args()


def req(metodo, caminho, corpo=None):
    c = http.client.HTTPConnection("127.0.0.1", A.porta, timeout=30)
    c.request(metodo, caminho, body=json.dumps(corpo) if corpo is not None else None,
              headers={"Content-Type": "application/json"})
    r = c.getresponse()
    dados = json.loads(r.read() or b"null")
    c.close()
    return r.status, dados, r.getheader("X-Rota-Servico")


def passo(titulo):
    print(f"\n\033[1m▶ {titulo}\033[0m", end="")
    print() if A.direto else input("  [Enter]")


def esperar(cond, timeout=60, rotulo="condição"):
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        try:
            if cond():
                return True
        except (OSError, KeyError, TypeError):
            pass
        time.sleep(0.2)
    sys.exit(f"   ✗ tempo esgotado esperando: {rotulo}")


def ao_mesmo_tempo(funcoes):
    """Todas as threads saem da largada juntas (Barrier): as requisições chegam sobrepostas."""
    barreira = threading.Barrier(len(funcoes))
    res = [None] * len(funcoes)

    def rodar(i, f):
        barreira.wait()
        res[i] = f()
    ts = [threading.Thread(target=rodar, args=(i, f)) for i, f in enumerate(funcoes)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return res


def parado():
    return req("GET", "/api/v1/metricas")[1]["ocioso"]


def notif(n):
    return {"restaurante_id": f"rest-{n % 20:04d}", "numero_pedido": f"CONS-{n:08d}", "plataforma": "RAPPI",
            "hora_notificacao": "2026-09-21T11:10:00-03:00", "distancia_km": 3.0,
            "descricao": f"Pedido consistência {n}. Tempo de preparo: 20 minutos."}


def criar(n):
    s, r, _ = req("POST", "/api/v1/notificacoes", notif(n))
    assert s == 202, r
    esperar(lambda: req("GET", f"/api/v1/notificacoes/{r['notificacao_id']}")[1].get("pedido_id"), rotulo="pedido")
    return req("GET", f"/api/v1/notificacoes/{r['notificacao_id']}")[1]["pedido_id"]


def main():
    try:
        req("GET", "/health")
    except OSError:
        sys.exit(f"nada em 127.0.0.1:{A.porta}; suba antes: docker compose up -d --wait")
    base = int(time.time()) % 1000000 * 100
    esperar(parado, rotulo="sistema parado")
    if req("GET", "/api/v1/metricas")[1]["pedidos_aguardando_entregador"]:
        sys.exit("há pedidos esperando entregador: a vaga livre do cenário 2 seria tomada pelo despacho "
                 "automático.\nRode com o sistema recém-iniciado: docker compose down -v && docker compose up -d --wait")

    passo("1. A mesma notificação chega 40 vezes ao mesmo tempo, pelas duas réplicas do gateway")
    res = ao_mesmo_tempo([lambda: req("POST", "/api/v1/notificacoes", notif(base))] * 40)
    ids = {r[1]["notificacao_id"] for r in res}
    gws = sorted({r[2] for r in res})
    print(f"   40 respostas {sorted({r[0] for r in res})} de {gws}; ids distintos: {len(ids)}")
    nid = ids.pop()
    esperar(lambda: req("GET", f"/api/v1/notificacoes/{nid}")[1]["duplicatas_recebidas"] == 39, rotulo="duplicatas")
    n = req("GET", f"/api/v1/notificacoes/{nid}")[1]
    print(f"   resultado: 1 pedido ({n['pedido_id']}), duplicatas_recebidas={n['duplicatas_recebidas']}")
    print("   por quê: o id vem do conteúdo (impressão digital) e o 'já existe?' + 'insere' acontece numa "
          "seção crítica só, no único dono das notificações (Pedidos)")

    passo("2. Dez redespachos ao mesmo tempo disputam a ÚNICA vaga de um entregador novo")
    pids = [criar(base + 10 + i) for i in range(10)]
    esperar(lambda: all(req("GET", f"/api/v1/pedidos/{p}")[1]["entregador_responsavel_id"] for p in pids),
            rotulo="atribuições")
    novo = f"ent-disputa-{base % 100000}"
    s, r, _ = req("POST", "/api/v1/entregadores", {"entregador_id": novo, "nome": "Disputa da Vaga",
                                                     "veiculo": "bike", "capacidade": 1})
    assert s == 201, r
    res = ao_mesmo_tempo([lambda p=p: (p,) + req("POST", f"/api/v1/pedidos/{p}/redespacho",
                                                  {"entregador_destino": novo})[:2] for p in pids])
    ganhou = [p for p, s, _ in res if s == 200]
    print(f"   respostas: {sum(1 for _, s, _ in res if s == 200)}x 200, "
          f"{sum(1 for _, s, _ in res if s == 409)}x 409 ('entregador destino está no limite de capacidade')")
    ent = next(e for e in req("GET", "/api/v1/entregadores")[1]["entregadores"] if e["entregador_id"] == novo)
    print(f"   {novo}: {ent['pedidos_em_aberto']}/{ent['capacidade']} pedidos (vencedor: {ganhou[0] if ganhou else '-'})")
    print("   por quê: a capacidade tem UM dono (Frota); 'tem vaga?' + 'atribui' é uma seção crítica lá")

    passo("3. O mesmo pedido: 8 redespachos e 4 confirmações de entrega ao mesmo tempo")
    for k in range(3):                                      # destinos com vaga, para o redespacho poder vencer
        req("POST", "/api/v1/entregadores", {"entregador_id": f"ent-extra-{base % 100000}-{k}", "nome": f"Extra {k}",
                                             "veiculo": "moto", "capacidade": 3})
    pid = criar(base + 99)
    esperar(lambda: req("GET", f"/api/v1/pedidos/{pid}")[1]["entregador_responsavel_id"], rotulo="atribuição")
    p0 = req("GET", f"/api/v1/pedidos/{pid}")[1]
    dono = p0["entregador_responsavel_id"]
    destinos = [f"ent-extra-{base % 100000}-{k % 3}" for k in range(8)]
    fs = [lambda d=d: ("redespacho -> " + d,) + req("POST", f"/api/v1/pedidos/{pid}/redespacho",
                                                    {"entregador_destino": d}) for d in destinos]
    fs += [lambda k=k: (f"entrega por {dono} cód. C{k}",) + req("POST", f"/api/v1/pedidos/{pid}/entrega",
                                                               {"entregador_id": dono, "codigo_confirmacao": f"C{k}"})
           for k in range(4)]
    res = ao_mesmo_tempo(fs)
    print(f"   antes: responsável {dono}, versão {p0['versao_atribuicao']}")

    def decisao(op, s, r):
        """(ordem, texto): a decisão que a Frota tomou para ESTE comando."""
        if s != 200:
            return 99, r["erro"]["mensagem"]
        if op.startswith("entrega"):
            return 50, f"ENTREGUE com o código {r['codigo_confirmacao']} (responsável naquele instante)"
        d = r["decisao_frota"]
        if not d["mudou"]:
            return 60, f"já estava com {d['entregador_responsavel_id']} (nada muda, v{d['versao_atribuicao']})"
        return d["versao_atribuicao"], f"moveu {d['de']} -> {d['entregador_responsavel_id']} (v{d['versao_atribuicao']})"
    for ordem, op, s, gw, texto in sorted((decisao(op, s, r)[0], op, s, gw, decisao(op, s, r)[1])
                                          for op, s, r, gw in res):
        print(f"   {gw:<9} {op:<38} {s}  {texto}")
    esperar(parado, rotulo="eventos aplicados")
    final = req("GET", f"/api/v1/pedidos/{pid}")[1]
    print(f"   final em Pedidos: responsável {final['entregador_responsavel_id']}, versão {final['versao_atribuicao']}, "
          f"status {final['status']}")
    print("   (cada redespacho que venceu subiu a versão; uma confirmação só vale para o responsável "
          "daquele instante; depois de entregue, nada muda)")

    passo("4. Auditoria: invariantes de cada serviço + Pedidos e Frota concordam sobre cada pedido")
    a = req("GET", "/api/v1/auditoria")[1]
    obs = req("GET", "/api/v1/metricas")[1]["detalhes"]["pedidos"]["contadores"].get("eventos_obsoletos_descartados", 0)
    print(f"   ok={a['ok']} verificação cruzada={a['verificacao_cruzada']} violações={a['violacoes'][:3]}")
    print(f"   eventos de atribuição velhos/repetidos descartados pela versão até agora: {obs}")
    if not a["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
