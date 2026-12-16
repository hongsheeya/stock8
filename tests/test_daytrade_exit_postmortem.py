"""KS day-trade exit post-mortem (scripts/audit-daytrade-exit-postmortem-readonly.py).

Synthetic bars and a temporary trade_log only; nothing under data/ is read.
"""
import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import itertools
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "exit_postmortem", Path(__file__).resolve().parents[1] / "scripts/audit-daytrade-exit-postmortem-readonly.py")
pm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pm)

DAY = "2026-12-01"
VWAP_EXIT = "지수 VWAP 회복 — 방향 추세 종료 청산 (지수 069500 +1.16% · VWAP 아래)"
SCHEMA = ('CREATE TABLE "trade_log" ("id" VARCHAR(32) NOT NULL PRIMARY KEY, "user_id" VARCHAR(64) NOT NULL, '
          '"cycle_id" VARCHAR(32) NOT NULL, "symbol" VARCHAR(16) NOT NULL, "event_type" VARCHAR(32) NOT NULL, '
          '"action" VARCHAR(8) NOT NULL, "order_no" VARCHAR(64) NOT NULL, "order_price" REAL NOT NULL, '
          '"order_qty" INTEGER NOT NULL, "filled_price" REAL, "filled_qty" INTEGER NOT NULL, "message" TEXT NOT NULL, '
          '"raw_response" TEXT NOT NULL, "created" DATETIME NOT NULL)')


def raw_bars(start, closes, highs=None, lows=None, volumes=None, day=DAY):
    first = pm.hhmm_to_min(start)
    return [{"timestamp": f"{day} {pm.hhmm(first + i)}", "date": day, "time": pm.hhmm(first + i),
             "open": close, "high": highs[i] if highs else close, "low": lows[i] if lows else close,
             "close": close, "volume": volumes[i] if volumes else 100} for i, close in enumerate(closes)]


def bars(start, closes, **kwargs):
    return pm.normalize_bars(raw_bars(start, closes, **kwargs), kwargs.get("day", DAY))


def at(clock, day=DAY):
    return dt.datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S")


def session(start_close, step, count=391):
    """09:00 ~ 15:30 one bar a minute; close moves `step` per minute."""
    return [start_close + step * i for i in range(count)]


class FakeStore:
    def __init__(self, data):
        self.data = data

    def get(self, day, symbol):
        return self.data.get((day, symbol))

    def day(self, day):
        return {"sources": {s: "etf" for (d, s) in self.data if d == day}}


class FakeLogs:
    def fallback_evidence(self, *args, **kwargs):
        return "로그 없음"


_ids = itertools.count(1)


def log_row(symbol, event_type, action, created, qty=0, price=0.0, reason="", order_time=None, order_no="",
            strategy="paper_regime_trend", avg=0.0, post=None):
    raw = {"symbol": symbol, "market": "KS", "strategy_id": strategy,
           "runtime": {"reason": reason, "avg_price": avg}, "order": {}}
    if order_time:
        raw["order"]["order_time"] = order_time
    if order_no:
        raw["order"]["order_no"] = order_no
    if post is not None:
        raw["runtime"]["post_position_qty"] = post
    return (f"id{next(_ids):08x}x", "user-a", f"daytrade:ks:{symbol}", symbol, event_type, action, order_no, 0.0,
            qty, price, qty, f"{symbol} {event_type} | {reason}", json.dumps(raw, ensure_ascii=False), created)


def make_db(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    conn.executemany("INSERT INTO trade_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


class MathTests(unittest.TestCase):
    def test_vwap_is_close_times_volume_with_zero_volume_as_one(self):
        b = bars("09:00", [100, 102, 101], volumes=[10, 0, 30])
        self.assertAlmostEqual(pm.cumulative_vwap(b, 1), (1000 + 102) / 11)
        self.assertAlmostEqual(pm.cumulative_vwap(b, 2), (1000 + 102 + 3030) / 41)

    def test_closed_five_minute_bucket_like_the_engine(self):
        b = bars("09:00", session(1000, 1))
        self.assertEqual(pm.closed_bucket_bar(b, pm.hhmm_to_min("12:37"), 5)[1]["time"], "12:34")
        self.assertEqual(pm.closed_bucket_bar(b, pm.hhmm_to_min("12:35"), 5)[1]["time"], "12:34")
        self.assertEqual(pm.closed_bucket_bar(b, pm.hhmm_to_min("12:39"), 5)[1]["time"], "12:34")
        self.assertEqual(pm.closed_bucket_bar(b, pm.hhmm_to_min("12:40"), 5)[1]["time"], "12:39")

    def test_index_view_ignores_bars_after_the_exit(self):
        b = bars("09:00", session(1000, 1))
        before = pm.index_view(b, pm.hhmm_to_min("12:37"), 5)
        b[-1]["close"] = b[-1]["close"] * 10   # a later bar must not move the VWAP
        after = pm.index_view(b, pm.hhmm_to_min("12:37"), 5)
        self.assertEqual(before, after)
        closes = [1000 + i for i in range(215)]   # 09:00 .. 12:34
        self.assertAlmostEqual(before["vwap"], sum(closes) / len(closes))
        self.assertAlmostEqual(before["move_pct"], (1214 / 1000 - 1) * 100)

    def test_mae_mfe_skip_entry_and_exit_minute_bars(self):
        b = bars("10:00", [100, 100, 101, 100, 100, 100, 100],
                 highs=[105, 101, 103, 102, 100.5, 110, 100], lows=[90, 99, 98.5, 99.5, 99, 80, 100])
        exc = pm.excursions(b, at("10:00:30"), at("10:05:10"), 100.0, 101.0)
        self.assertAlmostEqual(exc["mfe_pct"], 3.0)
        self.assertAlmostEqual(exc["mae_pct"], 1.5)
        self.assertEqual((exc["window_bars"], exc["window_expected"]), (4, 4))

    def test_same_minute_round_trip_uses_fill_prices(self):
        b = bars("10:00", [100], highs=[120], lows=[80])
        exc = pm.excursions(b, at("10:00:10"), at("10:00:50"), 100.0, 99.0)
        self.assertAlmostEqual(exc["mfe_pct"], 0.0)
        self.assertAlmostEqual(exc["mae_pct"], 1.0)
        self.assertEqual(exc["window_bars"], 0)

    def test_r_multiples_in_analysis(self):
        b = bars("10:00", [100, 100, 101, 100, 100, 100, 100],
                 highs=[105, 101, 103, 102, 100.5, 110, 100], lows=[90, 99, 98.5, 99.5, 99, 80, 100])
        ex = self._exit("122630", at("10:00:30"), 100.0, at("10:05:10"), 101.0, "방향 추세 장마감 평탄화 (오버나잇 미보유)")
        out = pm.analyze_exit(ex, FakeStore({(DAY, "122630"): b}), FakeLogs())
        self.assertAlmostEqual(out["realized_r"], 1 / 1.5)
        self.assertAlmostEqual(out["mae_r"], 1.0)
        self.assertAlmostEqual(out["mfe_r"], 2.0)

    def test_tracking_after_exit_and_close(self):
        b = bars("14:00", [100 + 0.1 * i for i in range(91)],
                 highs=[100.05 + 0.1 * i for i in range(91)], lows=[99.95 + 0.1 * i for i in range(91)])
        post = pm.track_after(b, at("14:00:20"), 100.0, (15, 30, 60), 60)
        self.assertAlmostEqual(post["horizons"][15]["pct"], 1.5)
        self.assertEqual(post["horizons"][30]["time"], "14:30")
        self.assertAlmostEqual(post["horizons"][60]["pct"], 6.0)
        self.assertAlmostEqual(post["day_close_pct"], 9.0)
        self.assertAlmostEqual(post["window_high_pct"], 6.05)
        self.assertTrue(pm.is_early(post))
        late = pm.track_after(b, at("15:10:05"), 107.0, (15, 30, 60), 60)
        self.assertIsNotNone(late["horizons"][15])
        self.assertIsNone(late["horizons"][30])
        self.assertTrue(late["window_truncated"])
        self.assertEqual(pm.outcome(late), (False, "당일 종가"))

    def test_early_rule(self):
        self.assertTrue(pm.is_early({"window_high_pct": 1.6, "day_close_pct": 0.2}))
        self.assertFalse(pm.is_early({"window_high_pct": 1.6, "day_close_pct": -0.1}))
        self.assertFalse(pm.is_early({"window_high_pct": 1.4, "day_close_pct": 0.5}))
        self.assertIsNone(pm.is_early(None))

    def test_tags(self):
        self.assertEqual(pm.tag_trade(-0.4, 0.1, "STOP"), "FAILED_STOP")
        self.assertEqual(pm.tag_trade(-1.05, 0.1, "INDEX_VWAP"), "FAILED_STOP")
        self.assertEqual(pm.tag_trade(1.0, 1.5, "CLOSE_FLATTEN"), "STRONG_WINNER")
        self.assertEqual(pm.tag_trade(0.2, 0.0, "INDEX_VWAP"), "WORKED")
        self.assertEqual(pm.tag_trade(0.1, 0.6, "INDEX_VWAP"), "FAILED_FADE")
        self.assertEqual(pm.tag_trade(-0.3, 0.2, "INDEX_VWAP"), "CHOPPY")
        self.assertEqual(pm.tag_trade(-0.3, None, "INDEX_VWAP"), "UNTAGGED")
        self.assertEqual(pm.tag_trade(None, 1.0, "STOP"), "UNTAGGED")

    def test_quadrants(self):
        self.assertEqual(pm.quadrant("COMPLIANT", True), "Q1 준수·유리")
        self.assertEqual(pm.quadrant("COMPLIANT", False), "Q2 준수·불리")
        self.assertEqual(pm.quadrant("VIOLATION", True), "Q3 위반·유리")
        self.assertEqual(pm.quadrant("VIOLATION", False), "Q4 위반·불리")
        self.assertEqual(pm.quadrant("BORDERLINE", False), "판정 불가")
        self.assertEqual(pm.quadrant("COMPLIANT", None), "판정 불가")

    @staticmethod
    def _exit(symbol, entry_time, entry, exit_time, exit_price, reason, strategy="paper_regime_trend"):
        return {"mode": "paper", "user": 1, "symbol": symbol, "name": "", "date": exit_time.strftime("%Y-%m-%d"),
                "strategy_id": strategy, "entry_time": entry_time, "entry_price": entry, "entry_reason": "",
                "entry_source": "fill", "exit_time": exit_time, "exit_time_source": "order_time",
                "exit_price": exit_price, "qty": 1, "position_before": 1, "reason": reason, "reason_source": "fill",
                "event_type": "DT_KS_SELL_FULL", "fills": 1, "residual_unlogged": 0}


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.up = bars("09:00", session(1000, 1))        # index above its lagging VWAP all day
        self.down = bars("09:00", session(2000, -1))     # index below its VWAP all day

    def test_fake_vwap_exit_on_an_up_day_is_a_violation(self):
        result = pm.check_index_rule(self.up, "BULL", at("12:37:27"), "vwap")
        self.assertEqual(result["verdict"], "VIOLATION")
        self.assertEqual(result["index_bar_time"], "12:34")
        self.assertGreater(result["index_gap_pct"], 0)

    def test_real_vwap_exits_are_compliant(self):
        self.assertEqual(pm.check_index_rule(self.down, "BULL", at("12:37:27"), "vwap")["verdict"], "COMPLIANT")
        self.assertEqual(pm.check_index_rule(self.up, "BEAR", at("12:37:27"), "vwap")["verdict"], "COMPLIANT")
        self.assertEqual(pm.check_index_rule(self.down, "BEAR", at("12:37:27"), "vwap")["verdict"], "VIOLATION")

    def test_borderline_within_five_hundredths(self):
        closes = [1000.0] * 391
        closes[214] = 1000.2   # 12:34, +0.02% over a VWAP of about 1000.0009
        result = pm.check_index_rule(bars("09:00", closes), "BULL", at("12:37:27"), "vwap")
        self.assertEqual(result["verdict"], "BORDERLINE")

    def test_decision_lag_reaches_the_previous_bucket(self):
        closes = [1000.0] * 391
        closes[214] = 990.0    # 12:34 below VWAP, 12:39 back above
        closes[219] = 1010.0
        b = bars("09:00", closes)
        self.assertEqual(pm.check_index_rule(b, "BULL", at("12:40:30"), "vwap")["verdict"], "VIOLATION")
        result = pm.check_index_rule(b, "BULL", at("12:40:05"), "vwap")
        self.assertEqual(result["verdict"], "COMPLIANT")
        self.assertEqual(result["index_bar_time"], "12:34")

    def test_open_mode_uses_move_from_open(self):
        self.assertEqual(pm.check_index_rule(self.down, "BULL", at("12:37:27"), "open")["verdict"], "COMPLIANT")
        self.assertEqual(pm.check_index_rule(self.up, "BULL", at("12:37:27"), "open")["verdict"], "VIOLATION")

    def test_no_index_bars_is_unknown(self):
        self.assertEqual(pm.check_index_rule(None, "BULL", at("12:37:27"), "vwap")["verdict"], "UNKNOWN")

    def test_stop_check(self):
        b = bars("10:00", [100, 99, 98.4, 98.6], lows=[100, 99, 98.4, 98.6])
        stop = 100 * (1 - 1.5 / 100)
        ok = pm.check_price_threshold(b, at("10:00:10"), at("10:03:20"), 98.6, stop, True, pm.DEFAULT_PARAMS, "손절가")
        self.assertEqual(ok["verdict"], "COMPLIANT")
        never = bars("10:00", [100, 99.5, 99.2, 99.0])
        bad = pm.check_price_threshold(never, at("10:00:10"), at("10:03:20"), 99.0, stop, True, pm.DEFAULT_PARAMS, "손절가")
        self.assertEqual(bad["verdict"], "VIOLATION")
        self.assertEqual(pm.check_price_threshold(None, at("10:00:10"), at("10:03:20"), 99.0, stop, True,
                                                  pm.DEFAULT_PARAMS, "손절가")["verdict"], "UNKNOWN")
        self.assertEqual(pm.check_price_threshold(None, at("10:00:10"), at("10:03:20"), 98.4, stop, True,
                                                  pm.DEFAULT_PARAMS, "손절가")["verdict"], "COMPLIANT")

    def test_close_flatten_window(self):
        def check(clock):
            ex = MathTests._exit("114800", at("12:00:00"), 1000.0, at(clock), 1001.0, "방향 추세 장마감 평탄화 (오버나잇 미보유)")
            ex["reason_cat"] = pm.classify_reason(ex["reason"])
            return pm.check_compliance(ex, FakeStore({}))["verdict"]
        self.assertEqual(check("15:10:20"), "COMPLIANT")
        self.assertEqual(check("14:55:00"), "VIOLATION")

    def test_symbol_vwap_and_trail(self):
        b = bars("10:00", [100, 101, 102, 99, 98])   # 10:04 forming at the exit
        self.assertEqual(pm.check_symbol_rule(b, at("10:04:20"), 98.5, "급등주 VWAP 이탈 청산",
                                              pm.DEFAULT_PARAMS)["verdict"], "COMPLIANT")
        trail = "급등주 고점 대비 -3% 추적 청산 (고점 103.00)"   # line 99.91: 10:03 close 99 is under it
        self.assertEqual(pm.check_symbol_rule(b, at("10:04:20"), 98.5, trail, pm.DEFAULT_PARAMS)["verdict"], "COMPLIANT")
        self.assertEqual(pm.check_symbol_rule(b, at("10:03:20"), 101.5, trail, pm.DEFAULT_PARAMS)["verdict"], "VIOLATION")

    def test_reason_and_strategy_classification(self):
        cases = {
            "방향 추세 장마감 평탄화 (오버나잇 미보유)": "CLOSE_FLATTEN",
            "급등주 편승 장마감 정리 (오버나잇 미보유)": "CLOSE_FLATTEN",
            "자동 손절가 확인 (평단가 -1.5%)": "STOP",
            "방향 추세 손절 (평단 -1.5%)": "STOP",
            "급등주 고점 대비 -3% 추적 청산 (고점 47,547.92)": "TRAIL_STOP",
            "급등주 VWAP 이탈 청산": "SYMBOL_VWAP",
            "거래량 돌파 실패 — VWAP/20봉 저점 이탈 청산": "SYMBOL_VWAP",
            "거래량 돌파 목표 +1% 달성 청산": "TAKE_PROFIT",
            "목표 수익 2.0% 달성 전량 청산": "TAKE_PROFIT",
            VWAP_EXIT: "INDEX_VWAP",
            "직전 유효 매도 신호를 빠른 청산 경로에서 재확인": "OTHER",
        }
        for reason, category in cases.items():
            self.assertEqual(pm.classify_reason(reason), category, reason)
        # The momentum close flatten reuses the trend wording: the entry decides.
        self.assertEqual(pm.strategy_group("", "급등주 편승 진입 · 전일 대비 +9.62%", "방향 추세 장마감 평탄화"), "MOMENTUM")
        self.assertEqual(pm.strategy_group("paper_momentum_ride", "", "방향 추세 장마감 평탄화"), "MOMENTUM")
        self.assertEqual(pm.strategy_group("vrev"), "VREV")


class TradeLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "data"
        self.db = self.root / "paper" / "trading.db"
        make_db(self.db, [
            log_row("122630", "DT_KS_BUY1", "BUY", f"{DAY} 10:00:31.1", 10, 100.0,
                    "상승 추세 진입 · 지수 069500 +1.20% · VWAP 위", "100030", "0000111111"),
            log_row("122630", "DT_KS_SELL_FULL_PENDING", "PENDING", f"{DAY} 10:30:06.0", 0, 0.0,
                    "지수 VWAP 회복 — 방향 추세 종료 청산 (지수 069500 +0.50% · VWAP 아래)", "103005", "0000123456"),
            log_row("122630", "DT_KS_SELL_FULL", "SELL", f"{DAY} 10:30:40.0", 10, 101.0,
                    "SELL_FULL 시장가 매도 체결 확인 ₩101", None, "0000123456"),
            log_row("233740", "DT_KS_BUY1", "BUY", f"{DAY} 11:00:01.0", 10, 50.0, "상승 추세 진입", "110000"),
            log_row("233740", "DT_KS_SELL_STOP_LOSS", "SELL", f"{DAY} 11:20:01.0", 6, 49.0,
                    "자동 손절가 확인 (평단가 -1.5%)", "112000", "0000222222", post=4),
            log_row("233740", "DT_KS_SELL_STOP_LOSS", "SELL", f"{DAY} 11:20:31.0", 4, 48.9,
                    "자동 손절가 확인 (평단가 -1.5%)", "112030", "0000222222", post=0),
            log_row("114800", "DT_KS_BUY1", "BUY", f"{DAY} 12:00:01.0", 100, 1000.0, "하락 추세 진입", "120000"),
            log_row("114800", "DT_KS_SELL_FULL", "SELL", f"{DAY} 12:30:01.0", 40, 1005.0,
                    "지수 VWAP 회복 — 방향 추세 종료 청산 (지수 069500 -0.10% · VWAP 위)", "123000", post=60),
            log_row("114800", "DT_KS_SELL_FULL", "SELL", f"{DAY} 15:11:01.0", 50, 1002.0,
                    "방향 추세 장마감 평탄화 (오버나잇 미보유)", "151100", post=10),
            log_row("251340", "DT_KS_BUY1_PENDING", "PENDING", f"{DAY} 13:00:01.0", 0, 0.0,
                    "하락 추세 진입 · 지수 229200 -1.12% · VWAP 아래", "130000"),
            log_row("251340", "DT_KS_SELL_FULL", "SELL", f"{DAY} 14:00:01.0", 1, 3015.0,
                    "지수 VWAP 회복 — 방향 추세 종료 청산 (지수 229200 +0.37% · VWAP 위)", "140000", avg=3070.0, post=534),
            log_row("252670", "DT_KS_BUY1", "BUY", f"{DAY} 09:40:01.0", 5, 900.0, "하락 추세 진입", "094000"),
            log_row("252670", "DT_KS_BUY1_ERROR", "ERROR", f"{DAY} 09:41:01.0", 0, 0.0, "하락 추세 진입"),
            log_row("122630", "DT_KS_BUY1", "BUY", "2026-11-30 10:00:01.0", 3, 90.0, "상승 추세 진입", "100000"),
        ])

    def tearDown(self):
        self.tmp.cleanup()

    def exits(self, since=DAY):
        rows = pm.load_trade_rows(self.db, "paper", since=since)
        fills, pendings = pm.resolve_fills(rows)
        return pm.build_exits(fills, pendings)

    def test_connection_is_read_only(self):
        conn = pm.open_ro(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM trade_log")
        finally:
            conn.close()

    def test_confirm_only_fill_takes_pending_reason_and_time(self):
        exits, _ = self.exits()
        ex = next(e for e in exits if e["symbol"] == "122630")
        self.assertEqual(ex["exit_time"], at("10:30:05"))
        self.assertEqual(ex["reason_source"], "pending")
        self.assertIn("지수 VWAP 회복", ex["reason"])
        self.assertEqual((ex["entry_time"], ex["entry_price"]), (at("10:00:30"), 100.0))

    def test_partial_fills_of_one_order_merge(self):
        exits, _ = self.exits()
        stop = [e for e in exits if e["symbol"] == "233740"]
        self.assertEqual(len(stop), 1)
        self.assertEqual((stop[0]["qty"], stop[0]["fills"]), (10, 2))
        self.assertAlmostEqual(stop[0]["exit_price"], (6 * 49.0 + 4 * 48.9) / 10)

    def test_split_exits_and_unlogged_residual(self):
        exits, issues = self.exits()
        split = [e for e in exits if e["symbol"] == "114800"]
        self.assertEqual([e["qty"] for e in split], [40, 50])
        self.assertEqual([e["position_before"] for e in split], [100, 60])
        self.assertTrue(all(e["residual_unlogged"] == 10 for e in split))
        self.assertIn(("RESIDUAL_QTY", "114800"), [(i["type"], i["symbol"]) for i in issues])

    def test_sell_without_buy_fill_restores_entry_from_receipt(self):
        exits, issues = self.exits()
        ex = next(e for e in exits if e["symbol"] == "251340")
        self.assertEqual((ex["entry_source"], ex["entry_time"], ex["entry_price"]), ("restored", at("13:00:00"), 3070.0))
        self.assertIn(("ENTRY_RESTORED", "251340"), [(i["type"], i["symbol"]) for i in issues])

    def test_buy_without_exit_and_error_rows_are_not_trades(self):
        exits, issues = self.exits()
        self.assertNotIn("252670", [e["symbol"] for e in exits])
        self.assertIn(("NO_EXIT", "252670"), [(i["type"], i["symbol"]) for i in issues])
        self.assertEqual(len(exits), 5)

    def test_day_filter_and_no_cross_day_matching(self):
        exits, issues = self.exits(since=None)
        self.assertIn(("NO_EXIT", "122630"), [(i["type"], i["symbol"]) for i in issues if i["date"] == "2026-11-30"])
        self.assertEqual(next(e for e in exits if e["symbol"] == "122630")["entry_price"], 100.0)

    def test_missing_bars_are_reported_not_filled(self):
        report = pm.run(self.root, ("paper",), DAY, DAY)
        for row in report["exits"]:
            self.assertIsNone(row["mae_pct"])
            self.assertIn("데이터 없음", row["excursion_status"])
            self.assertIsNone(row["post"])
        verdicts = {(r["symbol"], r["reason_cat"]): r["compliance"]["verdict"] for r in report["exits"]}
        self.assertEqual(verdicts[("122630", "INDEX_VWAP")], "UNKNOWN")
        self.assertEqual(verdicts[("114800", "CLOSE_FLATTEN")], "COMPLIANT")
        self.assertEqual(verdicts[("233740", "STOP")], "COMPLIANT")   # fill price already past the stop
        text = pm.render(report)
        self.assertIn("데이터 없음", text)
        self.assertNotIn("0000123456", text)


class MaskingTests(unittest.TestCase):
    def test_long_numbers_masked_codes_and_dates_kept(self):
        text = pm.mask_text("주문 0000123456 계좌 12345678-01 종목 122630 2026-12-01 12:37:27 ₩1,607,915")
        self.assertNotIn("0000123456", text)
        self.assertNotIn("12345678", text)
        for kept in ("122630", "2026-12-01", "12:37:27", "1,607,915"):
            self.assertIn(kept, text)
        self.assertEqual(pm.mask_obj({"n": 123456789, "s": "x 98765432"}), {"n": "*********", "s": "x ********"})

    def test_display_path_hides_home_and_user_hash(self):
        shown = pm.display_path(Path("C:/Users/someone/stock8/data/live/daytrade/abcdef0123abcdef0123abcd/x.jsonl"),
                                Path("C:/Users/someone/stock8/data"))
        self.assertEqual(shown, "live/daytrade/<user>/x.jsonl")
        self.assertNotIn("someone", pm.display_path(Path("C:/Users/someone/stock8/data")))


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "repo" / "data"
        self.out = base / "out"
        self.out.mkdir()
        archive = self.root / "paper" / "daytrade" / "ks_minute_archive"
        archive.mkdir(parents=True)
        # 069500 climbs all day (well above its VWAP); 122630 follows it.
        payload = {"date": DAY, "source": "test", "errors": {},
                   "bars": {"069500": raw_bars("09:00", session(80000, 10)),
                            "122630": raw_bars("09:00", session(59000, 2))}}
        (archive / f"{DAY}.json").write_text(json.dumps(payload), encoding="utf-8")
        (archive / "universe").mkdir()
        universe = {"date": DAY, "bars": {"005930": raw_bars("09:00", session(50000, 5))}, "partial_bars": {}}
        (archive / "universe" / f"{DAY}.json").write_text(json.dumps(universe), encoding="utf-8")
        history = self.root / "paper" / "daytrade" / "ks" / "recommendation_history"
        history.mkdir(parents=True)
        rec = {"kind": "recommendation", "market": "KS", "generated_at": f"{DAY} 10:05:30",
               "selected": {"symbol": "005930"},
               "leaderboard": [{"symbol": "122630", "name": "레버리지", "strategy_id": "volume_breakout"},
                               {"symbol": "005930", "name": "삼성전자", "strategy_id": "volume_breakout"},
                               {"symbol": "000660", "name": "하이닉스", "strategy_id": "vrev"}]}
        (history / f"{DAY}.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
        make_db(self.root / "paper" / "trading.db", [
            log_row("122630", "DT_KS_BUY1", "BUY", f"{DAY} 11:13:44.8", 27, 59266.0,
                    "상승 추세 진입 · 지수 069500 +1.08% · VWAP 위", "111344", "0000555555"),
            log_row("122630", "DT_KS_SELL_FULL", "SELL", f"{DAY} 12:37:34.5", 27, 59434.0,
                    VWAP_EXIT + " 주문 0000999999", "123731", "0000999999"),
        ])

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self):
        return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.rglob("*") if p.is_file()}

    def run_main(self, *extra):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            pm.main(["--data-root", str(self.root), "--mode", "paper", *extra])
        return buffer.getvalue()

    def test_full_run_flags_the_fake_exit_and_leaves_data_untouched(self):
        before = self.snapshot()
        text = self.run_main("--json-out", str(self.out / "r.json"), "--csv-out", str(self.out / "r.csv"))
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn("0000999999", text)
        self.assertIn("가짜 의심", text)
        data = json.loads((self.out / "r.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["exits"]), 1)
        ex = data["exits"][0]
        self.assertEqual((ex["compliance"]["verdict"], ex["compliance"]["index_bar_time"]), ("VIOLATION", "12:34"))
        self.assertTrue(ex["fake_vwap_suspect"])
        self.assertEqual(ex["entry_time"], f"{DAY} 11:13:44")
        known = {c["date"]: c for c in data["known_cases"]}
        self.assertTrue(known[DAY]["detected"])
        self.assertFalse(known["2026-11-09"]["found"])
        self.assertNotIn("0000999999", (self.out / "r.json").read_text(encoding="utf-8"))
        csv_text = (self.out / "r.csv").read_text(encoding="utf-8-sig")
        self.assertIn("fake_vwap_suspect", csv_text.splitlines()[0])
        self.assertNotIn("0000999999", csv_text)

    def test_missed_opportunities_skip_entered_symbols(self):
        report = pm.run(self.root, ("paper",))
        missed = {m["symbol"]: m for m in report["missed"]}
        self.assertNotIn("122630", missed)
        self.assertTrue(missed["005930"]["selected"])
        self.assertEqual((missed["005930"]["ref_time"], missed["005930"]["ref_price"]), ("10:04", 50000 + 5 * 64))
        self.assertAlmostEqual(missed["005930"]["track"]["horizons"][15]["pct"], ((50000 + 5 * 80) / 50320 - 1) * 100)
        self.assertIn("데이터 없음", missed["000660"]["status"])

    def test_refuses_to_write_inside_the_data_root(self):
        with self.assertRaises(SystemExit):
            self.run_main("--json-out", str(self.root / "paper" / "r.json"))
        self.assertFalse((self.root / "paper" / "r.json").exists())

    def test_data_root_found_above_a_worktree(self):
        worktree = self.root.parent / ".claude" / "worktrees" / "x"
        worktree.mkdir(parents=True)
        self.assertEqual(pm.find_data_root(start=worktree), self.root.resolve())


if __name__ == "__main__":
    unittest.main()
