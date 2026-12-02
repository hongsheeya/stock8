"""Fill and cost rules of research/2026-12/coin/frequent/study.py (no market data needed)."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    'coin_frequent', Path(__file__).resolve().parents[1] / 'research/2026-12/coin/frequent/study.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def grid_bars(rows):
    o, h, l, c = zip(*rows)
    return m.Bars.synthetic(o, h, l, c, tick=1.0)


class CostTests(unittest.TestCase):
    def test_half_tick_and_fee_on_both_sides(self):
        self.assertAlmostEqual(m.buy_cost(100, 1, 0.001), 100.5 * 1.001)
        self.assertAlmostEqual(m.sell_net(100, 1, 0.001), 99.5 * 0.999)
        self.assertAlmostEqual(m.buy_cost(100, 1, 0.0, half_tick=False), 100)


class GridFillTests(unittest.TestCase):
    # P0 = 100, +-20%, 4 steps -> lines 80 90 100 110 120; steps 2-3 start long.
    ROWS = [
        (100, 100, 90, 95),   # low touches 90 only: no fill
        (95, 96, 89, 92),     # trades through 90: step 1 buys
        (92, 101, 92, 99),    # through 100: step 1 sells
        (99, 101, 89, 95),    # buys again; the high through 100 is the same bar -> no sell
        (95, 101, 95, 100),   # sells next bar
    ]

    def test_touch_does_not_fill_and_no_same_bar_round_trip(self):
        g = m.grid_window(grid_bars(self.ROWS), 0, 5, 0.20, 4, 0.0, 0.0, half_tick=False)
        self.assertEqual(g['sells'], 2)
        self.assertAlmostEqual(g['r_g'], 2 * 0.25 / 90 * 10)
        self.assertAlmostEqual(g['pair_profit'], 2 * 0.25 / 90 * 10)

    def test_limit_fee_only_on_limit_fills(self):
        f = 0.0005
        g = m.grid_window(grid_bars(self.ROWS), 0, 5, 0.20, 4, f, 0.0, half_tick=False)
        q1 = 0.25 / (90 * (1 + f))
        self.assertAlmostEqual(g['pair_profit'], 2 * q1 * (100 * (1 - f) - 90 * (1 + f)))

    def test_same_average_holding_split(self):
        g = m.grid_window(grid_bars(self.ROWS), 0, 5, 0.20, 4, 0.0, 0.0, half_tick=False)
        self.assertAlmostEqual(g['r_avg'], 0.0)  # P_end == P0
        self.assertAlmostEqual(g['effect'], g['r_g'])


class BreakoutFillTests(unittest.TestCase):
    def _bars(self, day1_bar10_open):
        n = m.SLOTS
        o, h, l, c = [100.0] * (3 * n), [100.0] * (3 * n), [100.0] * (3 * n), [100.0] * (3 * n)
        h[5], l[7] = 105.0, 95.0                       # day 0 range = 10
        for i in range(n, n + 10):
            h[i] = 103.0                                # below target 105
        i = n + 10
        o[i], h[i], c[i] = day1_bar10_open, 107.0, 106.0
        o[2 * n] = 110.0                                # next 00:00 open
        return m.Bars.synthetic(o, h, l, c, tick=1.0)

    def test_fills_at_target_or_gap_open(self):
        for open_, want in ((104.0, 105.0), (106.0, 106.0)):
            b = self._bars(open_)
            sig = m.h2_signals(b, m.T0 + m.DAY, m.T0 + 2 * m.DAY)
            self.assertEqual(sig, [(1, 10, want)])
            tr = m.day_trades(b, sig, 0.001)
            self.assertAlmostEqual(tr[0][1], (want + 0.5) * 1.001)
            self.assertAlmostEqual(tr[0][3], (110.0 - 0.5) * 0.999)


if __name__ == '__main__':
    unittest.main()
