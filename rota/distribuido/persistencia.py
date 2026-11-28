"""Persistência local de cada serviço (SQLite num volume Docker).

Regra que torna a falha de um serviço SEGURA: o estado é gravado ANTES do ack da mensagem e
ANTES da resposta HTTP. Se o processo morrer:
  * antes de gravar  -> a mensagem não teve ack, o broker reentrega, o serviço processa de novo;
  * depois de gravar e antes do ack -> o broker reentrega, e o consumidor idempotente (impressão
    digital / pedido_id / versão) reconhece que já fez aquilo.
Em nenhum dos dois casos algo se perde ou se duplica.

Modelo: uma tabela chave-valor por tipo de entidade (o objeto vai como JSON). `rev` só deixa
gravar por cima uma versão MAIS NOVA da mesma entidade. Toda gravação acontece segurando o
lock da entidade em memória (L2 em Pedidos, o lock único na Frota); o lock do repositório é
"folha": quem o segura nunca pede outro.

SQLite em modo WAL com synchronous=NORMAL: sobrevive à queda do PROCESSO ou do container (o
cenário que demonstramos). Para sobreviver também a queda de energia do host, troque para
synchronous=FULL, ao custo de um fsync por transação.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS registro (
    tipo  TEXT NOT NULL,
    chave TEXT NOT NULL,
    rev   INTEGER NOT NULL,
    dados TEXT NOT NULL,
    PRIMARY KEY (tipo, chave)
);
CREATE TABLE IF NOT EXISTS alerta (
    seq   INTEGER PRIMARY KEY,
    dados TEXT NOT NULL
);
"""


class Repositorio:
    def __init__(self, caminho: str) -> None:
        pasta = os.path.dirname(os.path.abspath(caminho))
        os.makedirs(pasta, exist_ok=True)
        self.caminho = caminho
        self._lock = threading.Lock()
        self._con = sqlite3.connect(caminho, check_same_thread=False, isolation_level=None)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(_ESQUEMA)
        self._em_transacao = threading.local()

    @contextmanager
    def transacao(self):
        """Agrupa várias gravações num commit só (ex.: notificação + pedido)."""
        with self._lock:
            self._em_transacao.ativa = True
            self._con.execute("BEGIN")
            try:
                yield self
            except BaseException:
                self._con.execute("ROLLBACK")
                raise
            else:
                self._con.execute("COMMIT")
            finally:
                self._em_transacao.ativa = False

    def _exec(self, sql: str, params) -> None:
        if getattr(self._em_transacao, "ativa", False):
            self._con.execute(sql, params)          # já estamos dentro do lock e do BEGIN
        else:
            with self._lock:
                self._con.execute(sql, params)

    def salvar(self, tipo: str, chave: str, dados: dict, rev: int = 0) -> None:
        self._exec("INSERT INTO registro (tipo, chave, rev, dados) VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(tipo, chave) DO UPDATE SET rev = excluded.rev, dados = excluded.dados "
                   "WHERE excluded.rev >= registro.rev",
                   (tipo, chave, rev, json.dumps(dados, ensure_ascii=False, separators=(",", ":"))))

    def carregar(self, tipo: str) -> list[dict]:
        """Na ordem de inserção (o upsert preserva o rowid)."""
        with self._lock:
            linhas = self._con.execute("SELECT dados FROM registro WHERE tipo = ? ORDER BY rowid",
                                       (tipo,)).fetchall()
        return [json.loads(d) for (d,) in linhas]

    def salvar_alerta(self, seq: int, dados: dict) -> None:
        self._exec("INSERT OR REPLACE INTO alerta (seq, dados) VALUES (?, ?)",
                   (seq, json.dumps(dados, ensure_ascii=False, separators=(",", ":"))))

    def carregar_alertas(self, limite: int) -> list[dict]:
        with self._lock:
            linhas = self._con.execute("SELECT dados FROM alerta ORDER BY seq DESC LIMIT ?", (limite,)).fetchall()
        return [json.loads(d) for (d,) in reversed(linhas)]

    def fechar(self) -> None:
        with self._lock:
            self._con.close()


# ------------------------------------------------------------------ (des)serialização de dataclasses
def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else v


def para_dict(obj, datas=(), janelas=()) -> dict:
    d = {}
    for f in fields(obj):
        v = getattr(obj, f.name)
        if f.name in janelas:
            v = [[_iso(i), _iso(fim), m] for i, fim, m in v]
        elif f.name in datas:
            v = _iso(v)
        elif isinstance(v, (set, tuple)):
            v = list(v)
        d[f.name] = v
    return d


def de_dict(cls, d: dict, datas=(), janelas=()):
    nomes = {f.name for f in fields(cls)}
    args = {}
    for k, v in d.items():
        if k not in nomes:
            continue                              # campo antigo que deixou de existir
        if k in janelas:
            v = tuple((datetime.fromisoformat(i), datetime.fromisoformat(fim), m) for i, fim, m in v)
        elif k in datas and v is not None:
            v = datetime.fromisoformat(v)
        args[k] = v
    return cls(**args)
