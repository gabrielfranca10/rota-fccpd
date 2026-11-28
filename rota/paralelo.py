"""Recálculo da hora limite em PARALELO, com processos.

A tarefa pesada do sistema: quando a central declara uma janela de pico ou bloqueio, TODO pedido
em aberto precisa ter a hora limite recalculada. `calcular_hora_limite` simula o trajeto minuto a
minuto e, a cada minuto, percorre todas as janelas declaradas. É CPU puro, em Python.

Por que processos e não threads: no CPython, o GIL deixa só uma thread executar bytecode por vez.
Threads ajudam quando o trabalho espera I/O (a Entrega 1 inteira); aqui não há espera nenhuma,
então 8 threads levariam o mesmo tempo que 1. Com processos, cada um tem o seu interpretador e o
seu GIL, e o trabalho roda de fato em vários núcleos.

O que torna isso seguro: a função é PURA (mesma entrada -> mesma saída, não lê nem escreve estado
compartilhado) e o `Transito` é imutável. Cada processo recebe uma cópia (pickle) do trânsito e
de um lote de pedidos, e devolve só os resultados. Nenhum lock atravessa processos. Quem aplica os
resultados no estado é o processo principal, com os locks de sempre.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import threading
from concurrent.futures import ProcessPoolExecutor

from .transito import ResultadoSLA, Transito, calcular_hora_limite

# Abaixo disso, o custo de mandar o lote para outro processo (pickle + IPC) supera o ganho.
LIMIAR_PARALELO = 200
LOTES_POR_PROCESSO = 4        # lotes menores que N/P: um processo que termina cedo pega outro lote

Item = tuple  # (pedido_id, hora_notificacao, tempo_preparo_min, distancia_km, prioridade)


def calcular_lote(transito: Transito, itens: list) -> list[tuple[str, ResultadoSLA]]:
    """Roda DENTRO do processo filho. Também é a versão sequencial (chamada direto)."""
    return [(pid, calcular_hora_limite(transito, h, preparo, dist, prioridade))
            for pid, h, preparo, dist, prioridade in itens]


def _contexto():
    # "fork" copiaria um processo com várias threads e locks em uso (pika, HTTP, núcleo): um lock
    # copiado no meio do uso fica travado para sempre no filho. forkserver/spawn começam limpos.
    metodos = mp.get_all_start_methods()
    return mp.get_context("forkserver" if "forkserver" in metodos else "spawn")


class CalculadoraParalela:
    def __init__(self, processos: int | None = None, sempre_pool: bool = False) -> None:
        """`sempre_pool` (só para o benchmark): usa o pool mesmo com 1 processo e lote pequeno,
        para medir o custo de mandar o trabalho para outro processo sem ganho nenhum."""
        if processos is None:
            processos = os.cpu_count() or 1
        self.processos = max(0, int(processos))
        self._sempre_pool = sempre_pool and self.processos >= 1
        self._pool: ProcessPoolExecutor | None = None
        self._lock = threading.Lock()

    @property
    def paralela(self) -> bool:
        return self.processos >= 2 or self._sempre_pool

    def _obter_pool(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(max_workers=self.processos, mp_context=_contexto())
            return self._pool

    def aquecer(self) -> None:
        """Sobe os processos agora (custa ~centenas de ms) em vez de no primeiro recálculo."""
        if self.paralela:
            pool = self._obter_pool()
            for f in [pool.submit(calcular_lote, Transito(), []) for _ in range(self.processos)]:
                f.result()

    def processos_para(self, n_itens: int) -> int:
        """Quantos processos um lote desse tamanho realmente usa."""
        if self._sempre_pool:
            return self.processos
        return self.processos if self.paralela and n_itens >= LIMIAR_PARALELO else 1

    def calcular(self, transito: Transito, itens: list[Item]) -> dict[str, ResultadoSLA]:
        if self.processos_para(len(itens)) == 1 and not self._sempre_pool:
            return dict(calcular_lote(transito, itens))
        n_lotes = self.processos * LOTES_POR_PROCESSO
        tamanho = max(1, -(-len(itens) // n_lotes))          # divisão arredondando para cima
        lotes = [itens[i:i + tamanho] for i in range(0, len(itens), tamanho)]
        pool = self._obter_pool()
        resultado: dict[str, ResultadoSLA] = {}
        for parcial in pool.map(calcular_lote, [transito] * len(lotes), lotes):
            resultado.update(parcial)
        return resultado

    def fechar(self) -> None:
        with self._lock:
            if self._pool is not None:
                self._pool.shutdown(wait=True, cancel_futures=True)
                self._pool = None
