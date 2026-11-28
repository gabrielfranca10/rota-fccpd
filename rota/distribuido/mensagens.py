"""Contrato das mensagens trocadas pelos serviços através do RabbitMQ.

Topologia (declarada por TODOS os serviços na subida; declarar de novo é idempotente, então
não importa quem sobe primeiro):

  exchange rota.eventos (topic, durável)
     notificacao.recebida ─► fila pedidos.notificacoes  (produtor: gateway   consumidor: pedidos)
     pedido.criado        ─► fila frota.pedidos         (produtor: pedidos   consumidor: frota)
     pedido.recalculado   ─► fila frota.pedidos
     pedido.atribuido     ─► fila pedidos.frota         (produtor: frota     consumidor: pedidos)
     pedido.aguardando    ─► fila pedidos.frota

  exchange rota.mortas (fanout, durável) ─► fila rota.mortas
     recebe o que não pode ser processado: mensagem inválida (rejeitada na hora) ou mensagem
     que falhou LIMITE_ENTREGAS vezes seguidas. Nada é descartado em silêncio.

As filas são do tipo *quorum*: duráveis, gravam cada mensagem em disco antes de confirmar ao
produtor e contam as entregas (x-delivery-limit). Num cluster de RabbitMQ elas são replicadas
(Raft) — é o mesmo tipo de fila que a Entrega final vai usar para a replicação.

Toda mensagem é um envelope JSON:
  {"tipo": "pedido.criado", "versao_esquema": 1, "id": "...", "origem": "pedidos", "dados": {...}}
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

EXCHANGE = "rota.eventos"
EXCHANGE_MORTAS = "rota.mortas"
FILA_MORTAS = "rota.mortas"
LIMITE_ENTREGAS = 5
VERSAO_ESQUEMA = 1

# ------------------------------------------------------------------ tipos de evento (routing keys)
NOTIFICACAO_RECEBIDA = "notificacao.recebida"
PEDIDO_CRIADO = "pedido.criado"
PEDIDO_RECALCULADO = "pedido.recalculado"
PEDIDO_ATRIBUIDO = "pedido.atribuido"
PEDIDO_AGUARDANDO = "pedido.aguardando"

# ------------------------------------------------------------------ filas e o que cada uma recebe
FILA_NOTIFICACOES = "pedidos.notificacoes"
FILA_FROTA = "frota.pedidos"
FILA_PEDIDOS_FROTA = "pedidos.frota"

FILAS: dict[str, tuple[str, ...]] = {
    FILA_NOTIFICACOES: (NOTIFICACAO_RECEBIDA,),
    FILA_FROTA: (PEDIDO_CRIADO, PEDIDO_RECALCULADO),
    FILA_PEDIDOS_FROTA: (PEDIDO_ATRIBUIDO, PEDIDO_AGUARDANDO),
}
TODAS_AS_FILAS = (*FILAS, FILA_MORTAS)

ARGUMENTOS_FILA = {
    "x-queue-type": "quorum",
    "x-delivery-limit": LIMITE_ENTREGAS,
    "x-dead-letter-exchange": EXCHANGE_MORTAS,
}
ARGUMENTOS_FILA_MORTAS = {"x-queue-type": "quorum"}


class ErroPermanente(Exception):
    """A mensagem nunca vai ser processada com sucesso (inválida, adulterada): vai direto para a
    fila de mortas, sem novas tentativas. Qualquer OUTRA exceção devolve a mensagem para a fila."""


class BrokerIndisponivel(Exception):
    """Não foi possível publicar (broker fora, conexão caiu, confirmação não veio)."""


@dataclass(frozen=True)
class Mensagem:
    tipo: str
    dados: dict
    id_mensagem: str
    origem: str
    correlacao: str | None = None   # X-Request-Id da requisição que originou a mensagem
    reentregue: bool = False        # o broker já tinha entregue esta mensagem antes (sem ack)


def montar_envelope(tipo: str, dados: dict, origem: str, id_mensagem: str | None = None) -> tuple[bytes, str]:
    id_mensagem = id_mensagem or uuid.uuid4().hex
    corpo = {"tipo": tipo, "versao_esquema": VERSAO_ESQUEMA, "id": id_mensagem, "origem": origem,
             "dados": dados}
    return json.dumps(corpo, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), id_mensagem


def ler_envelope(corpo: bytes) -> dict:
    """Levanta ValueError se o corpo não for um envelope válido desta versão do contrato."""
    try:
        env = json.loads(corpo.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"corpo não é JSON UTF-8: {e}") from None
    if not isinstance(env, dict) or not isinstance(env.get("dados"), dict) or not isinstance(env.get("tipo"), str):
        raise ValueError("envelope sem 'tipo' ou 'dados'")
    if env.get("versao_esquema") != VERSAO_ESQUEMA:
        raise ValueError(f"versão de esquema não suportada: {env.get('versao_esquema')!r}")
    return env


def id_notificacao(digital: str) -> str:
    """Id DETERMINÍSTICO, derivado da impressão digital do conteúdo: a mesma notificação reenviada
    (retry do webhook, outra réplica do gateway, reentrega do broker) tem o mesmo id em qualquer
    nó, sem nenhuma coordenação entre eles."""
    return "notif_" + digital[:32]


def id_pedido(digital: str) -> str:
    """Também determinístico: reprocessar a mesma notificação nunca gera um pedido com outro id."""
    return "ped_" + digital[:32]
