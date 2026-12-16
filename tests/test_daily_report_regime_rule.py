"""Daily report: KS direction-trend rule tracking (default rule up to 12-14,
October rule from 12-15), per account, per-trade % net of a 0.10% round trip.

A read failure is 조회 실패, never 0 trades; won amounts stay per account.
"""
import datetime
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = _load("t_daily_report_regime_base", ROOT / "tests/test_daily_report.py")
report = base.report
Env, UID = base.Env, base.UID

DAY = datetime.date(2026, 12, 16)              # Wednesday, second session of the October rule
NOW = datetime.datetime(2026, 12, 16, 15, 40)
TREND = "paper_regime_trend"
_SEQ = [0]


def fill(created, symbol, side, qty, price, strategy=TREND, reason="", event=None, user=UID, raw=None, order_no=None):
    _SEQ[0] += 1
    if event is None:
        event = "DT_KS_BUY1" if side == "BUY" else "DT_KS_SELL_FULL"
    if raw is None:
        raw = json.dumps({"strategy_id": strategy, "name": "", "runtime": {"reason": reason, "realized": 0}},
                         ensure_ascii=False)
    return base.log(event, created, symbol=symbol, action=side, filled_qty=qty, filled_price=price,
                    order_no=str(_SEQ[0]) if order_no is None else order_no, raw=raw, user=user)


def trip(day, symbol, buy, sell, qty=10, strategy=TREND, reason="지수 시가 복귀"):
    return [fill(f"{day} 10:05:00", symbol, "BUY", qty, buy, strategy),
            fill(f"{day} 14:30:00", symbol, "SELL", qty, sell, strategy, reason)]


def regime(result, mode):
    for item in result["regime_rule"]["lanes"]:
        if item["mode"] == mode:
            return item
    raise AssertionError(mode)


class RegimeRuleTests(unittest.TestCase):
    def build(self, env, **kw):
        kw.setdefault("day", DAY)
        kw.setdefault("now", NOW)
        return env.build(**kw)

    def test_before_and_after_the_switch_per_account(self):
        env = Env(self)
        env.logs["LIVE"] = (trip("2026-12-11", "122630", 10000, 10200)       # before: +2.00 - 0.10
                            + trip("2026-12-15", "251340", 2685, 2645)         # after: -1.49 - 0.10
                            + trip("2026-12-16", "122630", 49280, 51060, qty=4, reason="방향 추세 장마감 평탄화"))
        env.logs["PAPER"] = trip("2026-12-16", "233740", 4323.09, 4355.54, qty=2280)
        result = self.build(env)
        rr = result["regime_rule"]
        self.assertEqual((rr["switch_day"], rr["baseline_start"], rr["min_days"]), ("2026-12-15", "2026-12-01", 20))
        self.assertEqual((rr["before_days"], rr["after_days"]), (10, 2))
        self.assertFalse(rr["verdict_ready"])
        self.assertEqual(rr["verdict_label"], "판정 전 (2/20거래일)")

        live = regime(result, "LIVE")
        self.assertTrue(live["ok"])
        self.assertEqual((live["before"]["n"], live["before"]["wins"], live["before"]["sum_pct"]), (1, 1, 1.9))
        after = live["after"]
        self.assertEqual((after["n"], after["wins"], after["win_rate"], after["days"]), (2, 1, 50.0, 2))
        expected = (2645 / 2685 - 1) * 100 - 0.10 + (51060 / 49280 - 1) * 100 - 0.10
        self.assertAlmostEqual(after["sum_pct"], round(expected, 2))
        self.assertAlmostEqual(after["mean_pct"], round(expected / 2, 3))
        self.assertEqual(len(live["today"]), 1)
        today = live["today"][0]
        self.assertEqual((today["symbol"], today["name"], today["entry"], today["exit"]),
                         ("122630", "KODEX 레버리지", "10:05", "14:30"))
        self.assertAlmostEqual(today["net_pct"], 3.51)
        self.assertEqual(today["exit_reason"], "방향 추세 장마감 평탄화")

        paper = regime(result, "PAPER")
        self.assertEqual((paper["before"]["n"], paper["after"]["n"]), (0, 1))
        self.assertIsNone(paper["before"]["win_rate"])
        self.assertAlmostEqual(paper["after"]["sum_pct"], 0.65)
        # Won amounts stay inside each account (seeds differ).
        self.assertNotIn("krw", rr)
        self.assertAlmostEqual(paper["after"]["krw"], round(2280 * (4355.54 - 4323.09) - 2280 * 4323.09 * 0.001), delta=1)

    def test_twenty_trading_days_make_the_verdict_ready(self):
        env = Env(self)
        day = datetime.date(2027, 1, 13)
        result = self.build(env, day=day, now=datetime.datetime(2027, 1, 13, 16, 0))
        rr = result["regime_rule"]
        expected = sum(1 for i in range((day - datetime.date(2026, 12, 15)).days + 1)
                       if not report.Calendar(base.domestic.KRX_HOLIDAYS).krx_closed_reason(
                           datetime.date(2026, 12, 15) + datetime.timedelta(days=i)))
        self.assertEqual(rr["after_days"], expected)
        self.assertEqual(rr["verdict_ready"], expected >= 20)
        self.assertEqual(rr["before_days"], 10)

    def test_other_strategies_markets_and_users_are_left_out(self):
        env = Env(self)
        env.logs["LIVE"] = (trip("2026-12-16", "122630", 100, 90, strategy="vrev")
                            + [fill("2026-12-16 10:00:00", "SOXS", "BUY", 1, 10.0, event="DT_US_BUY1"),
                               fill("2026-12-16 11:00:00", "SOXS", "SELL", 1, 11.0, event="DT_US_SELL_FULL")]
                            + [fill("2026-12-16 10:00:00", "233740", "BUY", 5, 4000, user="someone-else"),
                               fill("2026-12-16 11:00:00", "233740", "SELL", 5, 4400, user="someone-else")]
                            + [fill("2026-12-16 10:00:00", "114800", "BUY", 5, 1300, event="DT_KS_BUY1_PENDING")]
                            + trip("2026-11-28", "114800", 1000, 1100))  # before the baseline start
        live = regime(self.build(env), "LIVE")
        self.assertTrue(live["ok"])
        self.assertEqual((live["before"]["n"], live["after"]["n"], live["today"], live["open"]), (0, 0, [], []))
        self.assertEqual(live["notes"], [])

    def test_earlier_leftover_does_not_swallow_later_trades(self):
        # PAPER 11-09 style: bought 29, sold 25; the four shares never closed.
        env = Env(self)
        env.logs["PAPER"] = ([fill("2026-12-02 10:00:00", "122630", "BUY", 29, 60000),
                              fill("2026-12-02 11:00:00", "122630", "SELL", 25, 60500)]
                             + trip("2026-12-15", "122630", 48000, 48480))
        paper = regime(self.build(env), "PAPER")
        self.assertEqual((paper["before"]["n"], paper["after"]["n"]), (0, 1))
        self.assertAlmostEqual(paper["after"]["sum_pct"], 0.9)
        self.assertTrue(any("청산 기록 없이 남은 보유 1건" in n for n in paper["notes"]))

    def test_open_position_today_is_listed_not_counted(self):
        env = Env(self)
        env.logs["LIVE"] = [fill("2026-12-16 11:46:00", "233740", "BUY", 47, 4330)]
        live = regime(self.build(env, now=datetime.datetime(2026, 12, 16, 13, 0)), "LIVE")
        self.assertEqual(live["after"]["n"], 0)
        self.assertEqual(live["open"], [{"symbol": "233740", "name": "KODEX 코스닥150레버리지", "entry": "11:46", "qty": 47}])
        self.assertEqual(live["notes"], [])

    def test_unreadable_db_is_lookup_failure_never_zero(self):
        env = Env(self)
        env.skip_db.add("PAPER")
        env.logs["LIVE"] = trip("2026-12-16", "122630", 100, 101)
        result = self.build(env)
        paper = regime(result, "PAPER")
        self.assertFalse(paper["ok"])
        self.assertIn("DB 파일이 없습니다", paper["error"])
        self.assertIsNone(paper["before"])
        self.assertIsNone(paper["after"])
        self.assertTrue(regime(result, "LIVE")["ok"])

    def test_query_failure_is_its_own_and_keeps_the_rest_of_the_report(self):
        env = Env(self)
        env.logs["LIVE"] = trip("2026-12-15", "122630", 100, 101) + trip("2026-12-16", "122630", 100, 101)
        old = report.REGIME_MAX_ROWS
        report.REGIME_MAX_ROWS = 3
        self.addCleanup(setattr, report, "REGIME_MAX_ROWS", old)
        result = self.build(env)
        live = regime(result, "LIVE")
        self.assertFalse(live["ok"])
        self.assertIn("기록 과다", live["error"])
        self.assertTrue(result["sources"]["LIVE"]["ok"])
        self.assertTrue(regime(result, "PAPER")["ok"])

    def test_damaged_raw_response_does_not_break_the_query(self):
        env = Env(self)
        env.logs["LIVE"] = (trip("2026-12-16", "122630", 100, 102)
                            + [fill("2026-12-16 09:00:00", "005930", "BUY", 1, 70000, raw="{not json")])
        live = regime(self.build(env), "LIVE")
        self.assertTrue(live["ok"])
        self.assertEqual(live["after"]["n"], 1)

    def test_partial_fills_and_repeated_rows(self):
        env = Env(self)
        env.logs["LIVE"] = [fill("2026-12-16 10:00:00", "114800", "BUY", 6, 1300, order_no="A"),
                            fill("2026-12-16 10:00:01", "114800", "BUY", 6, 1300, order_no="A"),  # same row again
                            fill("2026-12-16 10:01:00", "114800", "BUY", 4, 1310, order_no="B"),
                            fill("2026-12-16 14:00:00", "114800", "SELL", 3, 1320, order_no="C"),
                            fill("2026-12-16 14:01:00", "114800", "SELL", 7, 1330, order_no="D", reason="손절")]
        live = regime(self.build(env), "LIVE")
        self.assertEqual(live["after"]["n"], 1)
        cost, proceeds = 6 * 1300 + 4 * 1310, 3 * 1320 + 7 * 1330
        self.assertAlmostEqual(live["today"][0]["net_pct"], round((proceeds - cost) / cost * 100 - 0.10, 2))
        self.assertEqual(live["today"][0]["exit_reason"], "손절")

    def test_sell_without_buy_is_noted(self):
        env = Env(self)
        env.logs["LIVE"] = [fill("2026-12-15 10:00:00", "251340", "SELL", 5, 2600)]
        live = regime(self.build(env), "LIVE")
        self.assertEqual(live["after"]["n"], 0)
        self.assertEqual(live["notes"], ["짝이 맞지 않는 체결은 집계에서 뺐습니다: 매수 기록 없는 매도 1건"])

    def test_non_admin_has_no_section(self):
        env = Env(self)
        self.assertIsNone(self.build(env, is_admin=False)["regime_rule"])

    def test_day_before_the_switch(self):
        env = Env(self)
        env.logs["LIVE"] = trip("2026-12-11", "122630", 100, 101)
        rr = self.build(env, day=datetime.date(2026, 12, 11), now=datetime.datetime(2026, 12, 11, 16, 0))["regime_rule"]
        self.assertEqual((rr["before_days"], rr["after_days"]), (9, 0))
        live = regime({"regime_rule": rr}, "LIVE")
        self.assertEqual((live["before"]["n"], live["after"]["n"], len(live["today"])), (1, 0, 1))


if __name__ == "__main__":
    unittest.main()
