"""Item 3: o recálculo paralelo dá EXATAMENTE o mesmo resultado que o sequencial."""
import random
import unittest
from datetime import datetime, timedelta

from rota.paralelo import LIMIAR_PARALELO, CalculadoraParalela, calcular_lote
from rota.relogio import BRT
from rota.transito import BLOQUEIO, PICO, Janela, Transito


def carga(n, n_janelas=12, semente=7):
    """Pedidos e janelas de trânsito sintéticos, determinísticos (mesma semente = mesma carga)."""
    rnd = random.Random(semente)
    base = datetime(2026, 9, 21, 10, 0, tzinfo=BRT)
    t = Transito()
    for k in range(n_janelas):
        inicio = base + timedelta(minutes=rnd.randrange(0, 600))
        t = t.com_janela(Janela(inicio, inicio + timedelta(minutes=rnd.randrange(10, 90)),
                                BLOQUEIO if k % 5 == 0 else PICO, f"janela {k}"))
    itens = [(f"ped_{i:05d}", base + timedelta(minutes=rnd.randrange(0, 480)), rnd.randrange(5, 60),
              round(rnd.uniform(0.5, 45), 1), rnd.choice(["PADRAO", "EXPRESSA"])) for i in range(n)]
    return t, itens


class TestRecalculoParalelo(unittest.TestCase):
    def test_paralelo_igual_ao_sequencial(self):
        transito, itens = carga(LIMIAR_PARALELO * 3)
        esperado = dict(calcular_lote(transito, itens))
        calc = CalculadoraParalela(3)
        try:
            obtido = calc.calcular(transito, itens)
        finally:
            calc.fechar()
        self.assertEqual(obtido, esperado)

    def test_lote_pequeno_nao_paga_o_custo_de_outro_processo(self):
        transito, itens = carga(10)
        calc = CalculadoraParalela(4)
        self.assertEqual(calc.calcular(transito, itens), dict(calcular_lote(transito, itens)))
        self.assertIsNone(calc._pool)              # nem chegou a criar o pool
        calc.fechar()


if __name__ == "__main__":
    unittest.main()
