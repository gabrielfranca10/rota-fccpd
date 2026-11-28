"""Cliente HTTP para as chamadas SÍNCRONAS entre serviços (comandos que precisam de resposta).

Eventos vão pelo broker; comandos que exigem um "sim/não" imediato (confirmar entrega,
redespachar, consultar) vão por HTTP. Toda chamada tem timeout: um serviço travado vira
`ServicoIndisponivel` (503 + Retry-After para o cliente), nunca uma thread presa para sempre.
"""
from __future__ import annotations

import http.client
import json
import time
from urllib.parse import urlparse

from ..dominio import ErroRota, ServicoIndisponivel
from ..http_api import REQUEST_ID


class ErroRemoto(ErroRota):
    """O outro serviço respondeu com erro (4xx/5xx): repassa status, código e mensagem dele."""

    def __init__(self, status: int, corpo) -> None:
        erro = corpo.get("erro", {}) if isinstance(corpo, dict) else {}
        super().__init__(erro.get("mensagem") or f"erro HTTP {status}", erro.get("detalhes") or {})
        self.status = status
        self.codigo = erro.get("codigo") or "ERRO_REMOTO"


class ClienteServico:
    def __init__(self, nome: str, url_base: str, timeout: float = 10.0, token: str | None = None) -> None:
        u = urlparse(url_base)
        if u.scheme != "http" or not u.hostname:
            raise ValueError(f"URL inválida para o serviço {nome}: {url_base!r}")
        self.nome, self.url_base = nome, url_base
        self._host, self._porta = u.hostname, u.port or 80
        self.timeout = timeout
        self.token = token          # segredo compartilhado entre os serviços (X-Rota-Token)

    def chamar(self, metodo: str, caminho: str, corpo=None, timeout: float | None = None):
        """Devolve (status, json). Levanta ServicoIndisponivel se não houve resposta."""
        dados = json.dumps(corpo).encode("utf-8") if corpo is not None else None
        cabecalhos = {"Content-Type": "application/json"}
        rid = REQUEST_ID.get()
        if rid:
            cabecalhos["X-Request-Id"] = rid
        if self.token:
            cabecalhos["X-Rota-Token"] = self.token
        conn = http.client.HTTPConnection(self._host, self._porta, timeout=timeout or self.timeout)
        try:
            conn.request(metodo, caminho, body=dados, headers=cabecalhos)
            resp = conn.getresponse()
            bruto = resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise ServicoIndisponivel(f"serviço {self.nome} indisponível; tente novamente em instantes",
                                      {"servico": self.nome, "causa": type(e).__name__}) from None
        finally:
            conn.close()
        try:
            return resp.status, (json.loads(bruto.decode("utf-8")) if bruto else None)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ServicoIndisponivel(f"serviço {self.nome} respondeu algo que não é JSON",
                                      {"servico": self.nome}) from None

    def exigir(self, metodo: str, caminho: str, corpo=None, timeout: float | None = None,
               idempotente: bool = False):
        """Como `chamar`, mas resposta de erro vira exceção (ErroRemoto).

        `idempotente=True`: se o outro serviço não respondeu (caiu, reiniciando, timeout), tenta de
        novo com espera crescente (0,2 s, 0,4 s e 0,8 s). Só é seguro porque repetir a operação não
        muda o resultado (ex.: liberar a vaga com o mesmo código de confirmação)."""
        tentativas = 4 if idempotente else 1
        for n in range(tentativas):
            try:
                status, dados = self.chamar(metodo, caminho, corpo, timeout)
                break
            except ServicoIndisponivel:
                if n == tentativas - 1:
                    raise
                time.sleep(0.2 * (2 ** n))
        if status >= 400:
            raise ErroRemoto(status, dados)
        return dados
