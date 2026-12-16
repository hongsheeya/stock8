import importlib.util
import json
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "edge_vs_beta_study", Path(__file__).resolve().parents[1] / "research/2026-12/edge-vs-beta/study.py")
study = importlib.util.module_from_spec(spec)
spec.loader.exec_module(study)


def synthetic(n, alpha, beta, noise, seed=7):
    rng = random.Random(seed)
    x = [rng.gauss(0, 0.01) for _ in range(n)]
    y = [alpha + beta * v + rng.gauss(0, noise) for v in x]
    return x, y


class TDistributionTests(unittest.TestCase):
    def test_known_quantiles_and_p_values(self):
        self.assertAlmostEqual(study.t_ppf(0.975, 10), 2.228139, places=4)
        self.assertAlmostEqual(study.t_ppf(0.975, 1), 12.7062, places=3)
        self.assertAlmostEqual(study.t_ppf(0.80, 10), 0.879058, places=4)
        self.assertAlmostEqual(study.t_two_sided_p(2.228139, 10), 0.05, places=4)
        self.assertAlmostEqual(study.t_two_sided_p(1.812461, 10), 0.10, places=4)
        self.assertAlmostEqual(study.t_cdf(0.0, 5), 0.5, places=10)

    def test_large_df_approaches_normal(self):
        self.assertAlmostEqual(study.t_ppf(0.975, 100000), 1.95998, places=3)


class RegressionTests(unittest.TestCase):
    def test_recovers_alpha_and_beta(self):
        x, y = synthetic(2000, 0.002, 1.5, 0.002)
        reg = study.ols(x, y)
        self.assertAlmostEqual(reg["beta"], 1.5, delta=0.05)
        self.assertAlmostEqual(reg["alpha"], 0.002, delta=0.0003)
        self.assertLess(reg["p_alpha"], 1e-6)
        lo, hi = reg["ci_alpha"]
        self.assertLess(lo, 0.002)
        self.assertGreater(hi, 0.002)

    def test_exact_line_and_hac_fields(self):
        x = [0.01, -0.02, 0.03, 0.0, 0.015]
        y = [0.001 + 2 * v for v in x]
        reg = study.ols(x, y)
        self.assertAlmostEqual(reg["alpha"], 0.001, places=12)
        self.assertAlmostEqual(reg["beta"], 2.0, places=10)
        self.assertEqual(reg["hac_lags"], study.hac_lags(5))

    def test_too_few_or_flat_baseline_returns_none(self):
        self.assertIsNone(study.ols([0.01, 0.02], [0.0, 0.1]))
        self.assertIsNone(study.ols([0.01] * 5, [0.0, 0.1, 0.2, 0.3, 0.4]))


class VerdictTests(unittest.TestCase):
    def test_small_sample_is_undecidable(self):
        x, y = synthetic(10, 0.01, 1.0, 0.001)
        self.assertEqual(study.verdict(study.ols(x, y)), "판정 불가")
        self.assertEqual(study.verdict(None), "판정 불가")

    def test_edge_negative_beta_and_wide(self):
        x, y = synthetic(200, 0.003, 1.0, 0.002)
        self.assertEqual(study.verdict(study.ols(x, y)), "엣지")
        x, y = synthetic(200, -0.003, 1.0, 0.002)
        self.assertEqual(study.verdict(study.ols(x, y)), "음의 알파")
        x, y = synthetic(400, 0.0, 1.0, 0.002)
        self.assertEqual(study.verdict(study.ols(x, y)), "베타")
        x, y = synthetic(400, 0.0, 0.0, 0.002)
        self.assertEqual(study.verdict(study.ols(x, y)), "엣지 없음(베타 불명확)")
        x, y = synthetic(25, 0.0, 1.0, 0.03)
        self.assertEqual(study.verdict(study.ols(x, y)), "판정 불가")


class RequiredSampleTests(unittest.TestCase):
    def test_required_n_matches_formula(self):
        n = study.required_n(0.01, 0.001)
        self.assertTrue(785 <= n <= 790, n)  # (1.96+0.84)^2 * 100 = 784.9 plus the t correction
        df = n - 2
        need = (study.t_ppf(0.975, df) + study.t_ppf(0.8, df)) ** 2 * 100
        self.assertGreaterEqual(n, need)
        df = n - 3
        self.assertLess(n - 1, (study.t_ppf(0.975, df) + study.t_ppf(0.8, df)) ** 2 * 100)

    def test_required_n_scales_and_handles_bad_input(self):
        self.assertLess(study.required_n(0.01, 0.002), study.required_n(0.01, 0.001))
        self.assertGreater(study.required_n(0.01, 0.001, k=2.0), study.required_n(0.01, 0.001))
        self.assertIsNone(study.required_n(0.0, 0.001))
        self.assertIsNone(study.required_n(None, 0.001))


class KsDailyTests(unittest.TestCase):
    calendar = ["2026-11-06", "2026-11-09", "2026-11-10"]

    def prices(self):
        p = {}
        for day, base in zip(self.calendar, (100.0, 101.0, 99.0)):
            p[("069500", day)] = {"open": base, "close": base}
            p[("122630", day)] = {"open": 1000.0, "close": 1020.0}
            p[("114800", day)] = {"open": 500.0, "close": 495.0}
        return p

    def fill(self, day, sym, side, qty, price):
        return {"day": day, "time": "10:00:00", "symbol": sym, "side": side, "qty": qty, "price": price, "order_no": ""}

    def test_round_trip_costs_and_baselines(self):
        fills = [self.fill("2026-11-09", "122630", "BUY", 10, 1000.0), self.fill("2026-11-09", "122630", "SELL", 10, 1010.0)]
        rows, notes = study.ks_daily(fills, [], self.prices(), self.calendar, ["2026-11-09", "2026-11-10"])
        day = rows[0]
        self.assertAlmostEqual(day["R_gross"], 0.01)
        cost = study.KS_FEE * (10000 + 10100)
        self.assertAlmostEqual(day["R_net"], (100 - cost) / 10000)
        self.assertAlmostEqual(day["B2_net"], 0.02 - 2 * study.KS_FEE)
        self.assertAlmostEqual(day["B1"], 101 / 100 - 1)
        self.assertEqual(rows[1]["R_net"], 0.0)  # enabled day without trades counts as zero
        self.assertNotIn("B2_net", rows[1])

    def test_repair_from_verification_and_residual_mark_to_market(self):
        fills = [self.fill("2026-11-09", "122630", "BUY", 29, 1000.0), self.fill("2026-11-09", "122630", "SELL", 25, 1010.0),
                 self.fill("2026-11-09", "114800", "BUY", 100, 500.0)]
        verif = [self.fill("2026-11-09", "122630", "BUY", 29, 1000.0), self.fill("2026-11-09", "122630", "SELL", 29, 1010.0)]
        rows, notes = study.ks_daily(fills, verif, self.prices(), self.calendar, ["2026-11-09"])
        parts = {p["symbol"]: p for p in rows[0]["parts"]}
        self.assertEqual(parts["122630"]["status"], "보정")
        self.assertAlmostEqual(parts["122630"]["pnl_gross"], 29 * 10)
        self.assertAlmostEqual(parts["114800"]["pnl_gross"], 100 * (495 - 500))  # held to the close, no next enabled day
        self.assertTrue(any("버림" in n for n in notes))

    def test_more_sells_than_buys_is_excluded(self):
        fills = [self.fill("2026-11-09", "122630", "SELL", 1, 1010.0)]
        rows, notes = study.ks_daily(fills, [], self.prices(), self.calendar, ["2026-11-09"])
        self.assertEqual(rows, [])
        self.assertTrue(any("제외" in n for n in notes))


class SoxlPathTests(unittest.TestCase):
    def test_equity_return_and_costs(self):
        bars = {"d0": {"close": 10.0}, "d1": {"close": 11.0}, "d2": {"close": 11.0}}
        txs = [{"date": "d2", "side": "SELL", "qty": 10, "price": 11.0, "commission": 0.275}]
        net = study.soxl_path((100.0, 20), txs, bars, ["d0", "d1", "d2"])
        self.assertAlmostEqual(net[1]["r_equity"], 20 / 300)
        self.assertAlmostEqual(net[1]["r_deployed"], 20 / 200)
        cost = 0.275 + 110 * study.SEC_FEE
        self.assertAlmostEqual(net[2]["r_equity"], -cost / 320)
        gross = study.soxl_path((100.0, 20), txs, bars, ["d0", "d1", "d2"], gross=True)
        self.assertAlmostEqual(gross[2]["r_equity"], 0.0)

    def test_flow_is_not_pnl(self):
        bars = {"d0": {"close": 10.0}, "d1": {"close": 10.0}}
        path = study.soxl_path((100.0, 10), [], bars, ["d0", "d1"], flows={"d1": (100.0, 13)})
        self.assertAlmostEqual(path[1]["flow"], 30.0)
        self.assertAlmostEqual(path[1]["r_equity"], 0.0)

    def test_date_alignment_moves_fill_to_prior_session(self):
        bars = {"2026-11-10": {"low": 9.0, "high": 10.0}, "2026-11-11": {"low": 11.0, "high": 12.0}}
        txs = [{"date": "2026-11-11", "side": "BUY", "qty": 1, "price": 9.5, "commission": 0}]
        shifted, flagged = study.align_dates(txs, bars, sorted(bars))
        self.assertEqual(txs[0]["date"], "2026-11-10")
        self.assertEqual(len(shifted), 1)
        self.assertEqual(flagged, [])


class ReadOnlyTests(unittest.TestCase):
    def test_open_ro_refuses_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.db"
            rw = sqlite3.connect(path)
            rw.execute("create table trade_log (id text)")
            rw.commit()
            rw.close()
            ro = study.open_ro(path)
            self.assertEqual(ro.execute("select count(*) from trade_log").fetchone()[0], 0)
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("insert into trade_log values ('x')")
            ro.close()

    def test_open_ro_does_not_create_missing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.db"
            with self.assertRaises(FileNotFoundError):
                study.open_ro(missing)
            self.assertFalse(missing.exists())

    def test_regime_fill_selection_uses_strategy_id(self):
        con = sqlite3.connect(":memory:")
        con.execute("create table trade_log (event_type text, symbol text, action text, order_no text, filled_qty int, "
                    "filled_price real, raw_response text, created text)")
        rows = [
            ("DT_KS_BUY1", "122630", "BUY", "A1", 10, 1000.0, json.dumps({"strategy_id": "paper_regime_trend"}), "2026-11-09 10:00:00"),
            ("DT_KS_BUY1", "122630", "BUY", "A1", 10, 1000.0, json.dumps({"strategy_id": "paper_regime_trend"}), "2026-11-09 10:00:01"),
            ("DT_KS_BUY1", "069500", "BUY", "A2", 5, 70000.0, json.dumps({"strategy_id": "paper_momentum_ride"}), "2026-11-09 10:01:00"),
            ("DT_KS_SELL_FULL_ERROR", "122630", "ERROR", "", 0, 0.0, json.dumps({"strategy_id": "paper_regime_trend"}), "2026-11-09 11:00:00"),
            ("DT_KS_SELL_FULL", "122630", "SELL", "A3", 10, 1010.0, json.dumps({"strategy_id": "paper_regime_trend"}), "2026-11-09 12:00:00"),
        ]
        con.executemany("insert into trade_log values (?,?,?,?,?,?,?,?)", rows)
        fills, counts = study.load_regime_fills(con, study.REGIME_ETFS)
        self.assertEqual([(f["side"], f["qty"]) for f in fills], [("BUY", 10), ("SELL", 10)])
        self.assertEqual(counts["다른 전략 체결(제외)"], 1)
        self.assertEqual(counts["중복(제외)"], 1)

    def test_mask_hides_long_digit_runs(self):
        synthetic_no = "12345" + "67890"  # made-up order number
        self.assertEqual(study.mask(f"order {synthetic_no} at 2026-11-09"), "order 1234**** at 2026-11-09")


if __name__ == "__main__":
    unittest.main()
