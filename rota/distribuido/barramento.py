"""Barramento de mensagens: o único ponto do código que conversa com o broker.

Duas implementações com a MESMA semântica:

* `BarramentoRabbit` — RabbitMQ de verdade (biblioteca `pika`), usado nos containers.
* `BarramentoMemoria` — broker em memória, para os testes automáticos rodarem sem Docker. Imita
  o que importa para a lógica (roteamento por chave, ack, devolução à fila, limite de entregas e
  fila de mortas), mas NÃO é durável nem atravessa processos.

Garantias do lado do produtor (`publicar`):
  * mensagem persistente (delivery_mode=2) em fila quorum durável;
  * *publisher confirms*: `publicar` só retorna depois que o broker confirma que gravou. Se não
    confirmar, levanta `BrokerIndisponivel` e quem chamou decide (o gateway devolve 503 e o
    cliente reenvia; os serviços guardam o evento para republicar — ver "anúncio" em pedidos/frota);
  * `mandatory=True`: mensagem sem fila de destino é erro, não some em silêncio.

Garantias do lado do consumidor (`consumir`):
  * ack MANUAL, só depois que o tratador terminou e o estado foi gravado. Se o processo morrer
    no meio, a mensagem não confirmada volta para a fila e é reentregue (pelo menos uma vez);
  * tratador levantou `ErroPermanente` -> nack sem devolver: vai para a fila de mortas;
  * qualquer outra exceção -> nack devolvendo à fila; depois de LIMITE_ENTREGAS tentativas o
    próprio broker manda para a fila de mortas (não fica em loop para sempre);
  * prefetch limitado: cada consumidor tem no máximo N mensagens sem ack (backpressure: um
    consumidor lento não recebe a fila inteira de uma vez);
  * conexão caiu -> o consumidor reconecta sozinho, com espera crescente.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable

from ..http_api import REQUEST_ID
from ..nucleo import Metricas
from .mensagens import (ARGUMENTOS_FILA, ARGUMENTOS_FILA_MORTAS, EXCHANGE, EXCHANGE_MORTAS, FILA_MORTAS,
                        FILAS, LIMITE_ENTREGAS, BrokerIndisponivel, ErroPermanente, Mensagem,
                        ler_envelope, montar_envelope)

log = logging.getLogger("rota.barramento")

Tratador = Callable[[Mensagem], None]
_ACK, _DEVOLVER, _MORTA = "ack", "devolver", "morta"


class _Base:
    """Contadores e a regra comum de 'o que fazer com a mensagem depois do tratador'."""

    def __init__(self, origem: str, metricas: Metricas | None) -> None:
        self.origem = origem
        self.metricas = metricas or Metricas()
        self._lock_contador = threading.Lock()
        self._em_processamento = 0

    def em_processamento(self) -> int:
        """Mensagens já entregues a este processo e ainda sem ack/nack."""
        with self._lock_contador:
            return self._em_processamento

    def _entrou(self) -> None:
        with self._lock_contador:
            self._em_processamento += 1

    def _saiu(self) -> None:
        with self._lock_contador:
            self._em_processamento -= 1

    def _executar(self, fila: str, tratador: Tratador, msg: Mensagem) -> str:
        token = REQUEST_ID.set(msg.correlacao)      # o id da requisição de origem segue nos logs
        t0 = time.perf_counter()
        try:
            tratador(msg)
        except ErroPermanente as e:
            log.error("mensagem %s (%s) da fila %s rejeitada, vai para %s: %s",
                      msg.id_mensagem, msg.tipo, fila, FILA_MORTAS, e)
            self.metricas.inc("mensagens_rejeitadas")
            return _MORTA
        except Exception:
            log.exception("falha tratando a mensagem %s (%s) da fila %s; ela volta para a fila",
                          msg.id_mensagem, msg.tipo, fila)
            self.metricas.inc("mensagens_devolvidas")
            return _DEVOLVER
        finally:
            REQUEST_ID.reset(token)
        # tempo de tratamento por fila (benchmark: onde o tempo vai, doc 09)
        self.metricas.inc(f"tratamento_us:{fila}", int((time.perf_counter() - t0) * 1e6))
        self.metricas.inc(f"tratadas:{fila}")
        self.metricas.inc("mensagens_processadas")
        return _ACK

    def _mensagem(self, corpo: bytes, chave: str, reentregue: bool, correlacao) -> Mensagem:
        env = ler_envelope(corpo)          # ValueError se inválido
        return Mensagem(tipo=chave or env["tipo"], dados=env["dados"], id_mensagem=str(env.get("id")),
                        origem=str(env.get("origem")), correlacao=correlacao, reentregue=reentregue)


# =============================================================================== RabbitMQ
class BarramentoRabbit(_Base):
    def __init__(self, url: str, origem: str, metricas: Metricas | None = None, heartbeat: int = 30) -> None:
        """`url` pode ser uma LISTA separada por vírgula (um endereço por nó do cluster). Cada
        conexão nova tenta os nós em sequência, começando por um diferente a cada vez: se um nó
        cai, a reconexão cai no próximo (failover do lado do cliente)."""
        super().__init__(origem, metricas)
        import pika                                   # só o modo distribuído precisa do pika
        from pika import exceptions as pexc
        self._pika, self._pexc = pika, pexc
        self._params = []
        for u in [u.strip() for u in url.split(",") if u.strip()]:
            p = pika.URLParameters(u)
            p.heartbeat = heartbeat
            p.blocked_connection_timeout = 30
            p.connection_attempts = 1
            p.socket_timeout = 5
            p.client_properties = {"connection_name": origem}
            self._params.append(p)
        if not self._params:
            raise ValueError("nenhuma URL de broker informada")
        self.nos = [f"{p.host}:{p.port}" for p in self._params]
        self._proximo = sum(origem.encode()) % len(self._params)   # espalha os serviços pelos nós
        self._lock_rodizio = threading.Lock()
        # pika NÃO é thread-safe: cada thread que publica tem a SUA conexão e o seu canal
        self._local = threading.local()
        self._lock = threading.Lock()
        self._conexoes_publicacao: list = []
        self._consumo: list = []                     # (thread, estado mutável [conexão, canal])
        self._parar = threading.Event()
        self._lock_admin = threading.Lock()
        self._admin = None                            # (conexão, canal) só para consultar filas

    def _conectar(self):
        with self._lock_rodizio:
            i = self._proximo
            self._proximo = (self._proximo + 1) % len(self._params)
        ordem = self._params[i:] + self._params[:i]
        conn = self._pika.BlockingConnection(ordem if len(ordem) > 1 else ordem[0])
        # em qual nó conectou (aparece nos logs de reconexão da demo de falhas)
        conn.rota_no = getattr(getattr(getattr(conn, "_impl", None), "params", None), "host", "?")
        return conn

    # ------------------------------------------------------------------ topologia
    def declarar_topologia(self, timeout: float = 120.0) -> None:
        """Cria exchanges, filas e bindings. Espera o broker subir (com timeout)."""
        limite, espera = time.monotonic() + timeout, 0.5
        while True:
            try:
                conn = self._conectar()
            except (self._pexc.AMQPConnectionError, OSError) as e:
                if time.monotonic() > limite:
                    raise BrokerIndisponivel(f"broker não respondeu em {timeout:.0f} s: {e!r}") from e
                log.warning("broker ainda não disponível (%s); nova tentativa em %.1f s", type(e).__name__, espera)
                time.sleep(espera)
                espera = min(espera * 2, 5.0)
                continue
            try:
                ch = conn.channel()
                ch.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
                ch.exchange_declare(EXCHANGE_MORTAS, exchange_type="fanout", durable=True)
                ch.queue_declare(FILA_MORTAS, durable=True, arguments=ARGUMENTOS_FILA_MORTAS)
                ch.queue_bind(FILA_MORTAS, EXCHANGE_MORTAS)
                for fila, chaves in FILAS.items():
                    ch.queue_declare(fila, durable=True, arguments=ARGUMENTOS_FILA)
                    for chave in chaves:
                        ch.queue_bind(fila, EXCHANGE, routing_key=chave)
            finally:
                conn.close()
            log.info("topologia do broker declarada (%d filas)", len(FILAS) + 1)
            return

    # ------------------------------------------------------------------ produtor
    def _canal_publicacao(self):
        ch = getattr(self._local, "canal", None)
        if ch is not None and ch.is_open:
            return ch
        conn = self._conectar()
        ch = conn.channel()
        ch.confirm_delivery()                         # publisher confirms
        self._local.conexao, self._local.canal = conn, ch
        with self._lock:
            self._conexoes_publicacao.append(conn)
        return ch

    def _descartar_canal_publicacao(self) -> None:
        conn = getattr(self._local, "conexao", None)
        self._local.conexao = self._local.canal = None
        if conn is not None:
            with self._lock:
                if conn in self._conexoes_publicacao:
                    self._conexoes_publicacao.remove(conn)
            try:
                conn.close()
            except Exception:
                pass

    def publicar(self, tipo: str, dados: dict, *, id_mensagem: str | None = None,
                 correlacao: str | None = None) -> str:
        corpo, mid = montar_envelope(tipo, dados, self.origem, id_mensagem)
        props = self._pika.BasicProperties(
            content_type="application/json", delivery_mode=2, message_id=mid, type=tipo,
            correlation_id=correlacao or REQUEST_ID.get(), app_id=self.origem, timestamp=int(time.time()))
        # duas tentativas: a conexão desta thread pode ter caído por inatividade (heartbeat)
        for tentativa in (1, 2):
            try:
                ch = self._canal_publicacao()
                ch.basic_publish(EXCHANGE, tipo, corpo, properties=props, mandatory=True)
            except self._pexc.UnroutableError:
                raise RuntimeError(f"nenhuma fila recebe '{tipo}': topologia não declarada?") from None
            except (self._pexc.AMQPError, OSError) as e:
                self._descartar_canal_publicacao()
                if tentativa == 2:
                    self.metricas.inc("publicacoes_falhas")
                    raise BrokerIndisponivel(f"falha publicando '{tipo}': {e!r}") from e
                continue
            self.metricas.inc("mensagens_publicadas")
            return mid
        raise AssertionError("inalcançável")

    # ------------------------------------------------------------------ consumidor
    def consumir(self, fila: str, tratador: Tratador, *, consumidores: int = 1, prefetch: int = 10) -> None:
        self._parar.clear()
        for i in range(consumidores):
            estado: list = [None, None]
            t = threading.Thread(target=self._loop_consumidor, args=(fila, tratador, prefetch, estado),
                                 name=f"consumidor-{fila}-{i}", daemon=True)
            with self._lock:
                self._consumo.append((t, estado))
            t.start()

    def _loop_consumidor(self, fila: str, tratador: Tratador, prefetch: int, estado: list) -> None:
        espera = 0.5
        while not self._parar.is_set():
            conn = None
            try:
                conn = self._conectar()
                ch = conn.channel()
                ch.basic_qos(prefetch_count=prefetch)
                ch.basic_consume(fila, on_message_callback=lambda c, m, p, b: self._ao_entregar(fila, tratador, c, m, p, b))
                with self._lock:
                    estado[0], estado[1] = conn, ch
                if self._parar.is_set():            # pediram para parar enquanto conectava
                    break
                log.info("consumindo a fila %s (prefetch %d) no nó %s", fila, prefetch, conn.rota_no)
                espera = 0.5
                ch.start_consuming()                 # volta quando stop_consuming() é chamado
            except (self._pexc.AMQPError, OSError) as e:
                if self._parar.is_set():
                    break
                log.warning("conexão com o broker perdida na fila %s (%s); reconectando em %.1f s",
                            fila, type(e).__name__, espera)
                self.metricas.inc("reconexoes_broker")
                self._parar.wait(espera)
                espera = min(espera * 2, 10.0)
            finally:
                with self._lock:
                    estado[0] = estado[1] = None
                if conn is not None and conn.is_open:
                    try:
                        conn.close()
                    except Exception:
                        pass

    def _ao_entregar(self, fila, tratador, ch, method, props, corpo) -> None:
        self._entrou()
        try:
            try:
                msg = self._mensagem(corpo, method.routing_key, method.redelivered, props.correlation_id)
            except ValueError as e:
                log.error("mensagem ilegível na fila %s vai para %s: %s", fila, FILA_MORTAS, e)
                self.metricas.inc("mensagens_rejeitadas")
                ch.basic_nack(method.delivery_tag, requeue=False)
                return
            decisao = self._executar(fila, tratador, msg)
            if decisao == _ACK:
                ch.basic_ack(method.delivery_tag)
            else:
                ch.basic_nack(method.delivery_tag, requeue=(decisao == _DEVOLVER))
        finally:
            self._saiu()

    def parar_consumo(self, timeout: float = 10.0) -> None:
        """Para de receber mensagens. A que está sendo tratada termina e recebe o ack; as que
        estavam no prefetch sem ack voltam para a fila quando a conexão fecha."""
        self._parar.set()
        with self._lock:
            consumo = list(self._consumo)
            self._consumo.clear()
        for _, estado in consumo:
            with self._lock:
                conn, ch = estado
            if conn is not None and conn.is_open:
                try:
                    conn.add_callback_threadsafe(ch.stop_consuming)
                except Exception:
                    pass
        limite = time.monotonic() + timeout
        for t, _ in consumo:
            t.join(max(0.0, limite - time.monotonic()))

    # ------------------------------------------------------------------ consultas
    def profundidade(self, fila: str) -> int | None:
        """Mensagens prontas na fila (sem contar as entregues e ainda sem ack). None = broker fora."""
        with self._lock_admin:
            for _ in (1, 2):
                try:
                    if self._admin is None or not self._admin[1].is_open:
                        conn = self._conectar()
                        self._admin = (conn, conn.channel())
                    return self._admin[1].queue_declare(fila, passive=True).method.message_count
                except (self._pexc.AMQPError, OSError):
                    self._fechar_admin()
            return None

    def _fechar_admin(self) -> None:
        if self._admin is not None:
            try:
                self._admin[0].close()
            except Exception:
                pass
        self._admin = None

    def fechar(self) -> None:
        self.parar_consumo()
        with self._lock:
            conexoes = list(self._conexoes_publicacao)
            self._conexoes_publicacao.clear()
        for conn in conexoes:
            try:
                conn.close()
            except Exception:
                pass
        with self._lock_admin:
            self._fechar_admin()


# =============================================================================== em memória
class BrokerMemoria:
    """O 'servidor' em memória: compartilhado por todos os serviços de um teste."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._filas: dict[str, deque] = {f: deque() for f in (*FILAS, FILA_MORTAS)}
        self._sem_ack: dict[str, int] = {f: 0 for f in self._filas}
        self.disponivel = True       # False simula o broker fora do ar

    def publicar(self, tipo: str, corpo: bytes, correlacao) -> None:
        with self._cond:
            if not self.disponivel:
                raise BrokerIndisponivel("broker em memória marcado como indisponível")
            destinos = [f for f, chaves in FILAS.items() if tipo in chaves]
            if not destinos:
                raise RuntimeError(f"nenhuma fila recebe '{tipo}'")
            for f in destinos:
                self._filas[f].append([corpo, tipo, correlacao, 0])
            self._cond.notify_all()

    def publicar_bruto(self, fila: str, corpo: bytes, tipo: str = "?") -> None:
        """Só para testes: põe bytes arbitrários na fila (simula um produtor com defeito)."""
        with self._cond:
            self._filas[fila].append([corpo, tipo, None, 0])
            self._cond.notify_all()

    def obter(self, fila: str, timeout: float):
        with self._cond:
            if not self._filas[fila]:
                self._cond.wait(timeout)
            if not self._filas[fila]:
                return None
            item = self._filas[fila].popleft()
            item[3] += 1
            self._sem_ack[fila] += 1
            return item

    def concluir(self, fila: str, item, decisao: str) -> None:
        with self._cond:
            self._sem_ack[fila] -= 1
            if decisao == _DEVOLVER and item[3] < LIMITE_ENTREGAS:
                self._filas[fila].appendleft(item)
            elif decisao != _ACK:
                self._filas[FILA_MORTAS].append(item)
            self._cond.notify_all()

    def profundidade(self, fila: str) -> int | None:
        with self._cond:
            return len(self._filas[fila]) if self.disponivel else None


class BarramentoMemoria(_Base):
    def __init__(self, broker: BrokerMemoria, origem: str, metricas: Metricas | None = None) -> None:
        super().__init__(origem, metricas)
        self.broker = broker
        self._threads: list[threading.Thread] = []
        self._parar = threading.Event()

    def declarar_topologia(self, timeout: float = 0) -> None:
        pass

    def publicar(self, tipo: str, dados: dict, *, id_mensagem: str | None = None,
                 correlacao: str | None = None) -> str:
        corpo, mid = montar_envelope(tipo, dados, self.origem, id_mensagem)
        try:
            self.broker.publicar(tipo, corpo, correlacao or REQUEST_ID.get())
        except BrokerIndisponivel:
            self.metricas.inc("publicacoes_falhas")
            raise
        self.metricas.inc("mensagens_publicadas")
        return mid

    def consumir(self, fila: str, tratador: Tratador, *, consumidores: int = 1, prefetch: int = 10) -> None:
        self._parar.clear()
        for i in range(consumidores):
            t = threading.Thread(target=self._loop, args=(fila, tratador), name=f"consumidor-{fila}-{i}",
                                 daemon=True)
            self._threads.append(t)
            t.start()

    def _loop(self, fila: str, tratador: Tratador) -> None:
        while not self._parar.is_set():
            item = self.broker.obter(fila, 0.05)
            if item is None:
                continue
            self._entrou()
            try:
                corpo, tipo, correlacao, entregas = item
                try:
                    msg = self._mensagem(corpo, tipo, entregas > 1, correlacao)
                except ValueError as e:
                    log.error("mensagem ilegível na fila %s vai para %s: %s", fila, FILA_MORTAS, e)
                    self.metricas.inc("mensagens_rejeitadas")
                    self.broker.concluir(fila, item, _MORTA)
                    continue
                self.broker.concluir(fila, item, self._executar(fila, tratador, msg))
            finally:
                self._saiu()

    def parar_consumo(self, timeout: float = 10.0) -> None:
        self._parar.set()
        limite = time.monotonic() + timeout
        for t in self._threads:
            t.join(max(0.0, limite - time.monotonic()))
        self._threads.clear()

    def profundidade(self, fila: str) -> int | None:
        return self.broker.profundidade(fila)

    def fechar(self) -> None:
        self.parar_consumo()


__all__ = ["BarramentoRabbit", "BarramentoMemoria", "BrokerMemoria", "BrokerIndisponivel",
           "ErroPermanente", "Mensagem"]
