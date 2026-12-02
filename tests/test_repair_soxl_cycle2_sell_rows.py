"""One-off repair of the two SOXL cycle #2 sell rows (scripts/repair_soxl_cycle2_sell_rows.py)."""
import importlib.util
import json
import pathlib
import sqlite3
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("repair_soxl_cycle2", ROOT / "scripts/repair_soxl_cycle2_sell_rows.py")
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)

C = repair.CYCLE_ID


def _db(path, *, sell2_events=1, cycle_status="ACTIVE"):
    db = sqlite3.connect(path)
    db.executescript("""
        create table trading_cycle (id text, symbol text, status text, total_qty integer);
        create table cycle_trade (id text, cycle_id text, action text, broker_order_no text, trade_date text,
            filled_qty integer, filled_price real, filled_amount real, commission real, avg_buy_price real,
            profit_rate real, total_qty_after integer, total_spent_after real);
        create table trade_log (id text, cycle_id text, event_type text, message text, created text);
    """)
    db.execute("insert into trading_cycle values (?, 'SOXL', ?, 149)", (C, cycle_status))
    db.execute("insert into cycle_trade values ('s1', ?, 'SELL', '0030242839', '2026-11-23', 30, 43.21, 1296.3, 3.24,"
               " 43.760645, -1.51, 1, 43.7606)", (C,))
    db.execute("insert into cycle_trade values ('s2', ?, 'SELL', '0030897681', '2026-11-27', 16, 36.57, 585.12, 1.46,"
               " 33.03873, 10.41, 15, 495.581)", (C,))
    db.execute("insert into cycle_trade values ('s3', ?, 'SELL', '0030122961', '2026-11-30', 14, 39.6, 554.4, 1.39,"
               " 33.03873, 19.56, 1, 33.0387)", (C,))
    # 12/01 SELL 14 kept its fill values and is not a target.
    db.execute("insert into cycle_trade values ('s4', ?, 'SELL', '0030370495', '2026-12-01', 14, 45.67, 639.38, 1.6,"
               " 75.3223, -39.52, 121, 9113.9983)", (C,))
    db.execute("insert into trade_log values ('e1', ?, 'IB_PARTIAL_SELL_FILLED', '분할 매도 체결: 30/165주 @ $43.21, "
               "수수료 $3.24, 실현수익 $-1251.43, 재투입 가능금 $2298.39, 잔량 135주', '2026-11-24 22:45:49')", (C,))
    for i in range(sell2_events):
        db.execute("insert into trade_log values (?, ?, 'IB_PARTIAL_SELL_FILLED', '분할 매도 체결: 16/165주 @ $36.57, "
                   "수수료 $1.46, 실현수익 $-623.54, 재투입 가능금 $743.51, 잔량 149주', '2026-11-28 11:31:04')",
                   (f"e2{i}", C))
    db.execute("insert into trade_log values ('e3', ?, 'IB_PARTIAL_SELL_FILLED', '분할 매도 체결: 14/149주 @ $39.60, "
               "수수료 $1.39, 실현수익 $-503.29, 재투입 가능금 $1296.52, 잔량 135주', '2026-12-01 10:24:27')", (C,))
    db.execute("insert into trade_log values ('e4', ?, 'IB_PARTIAL_SELL_FILLED', '분할 매도 체결: 14/135주 @ $45.67, "
               "수수료 $1.60, 실현수익 $-416.73, 재투입 가능금 $1951.54, 잔량 121주', '2026-12-02 06:06:06')", (C,))
    db.commit()
    db.close()


class RepairSellRowsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(pathlib.Path(self.tmp.name) / "live.db")

    def plan(self):
        db = repair._connect(self.path)
        try:
            return repair.build_plan(db)
        finally:
            db.close()

    def test_plan_restores_the_fill_event_values(self):
        _db(self.path)
        plan = self.plan()
        self.assertEqual(plan["refusals"], [])
        by_id = {r["id"]: r["proposed"] for r in plan["rows"]}
        self.assertEqual(by_id["s2"], {"avg_buy_price": 75.45, "profit_rate": -51.65, "total_qty_after": 149,
                                       "total_spent_after": 11242.05})
        self.assertAlmostEqual(by_id["s1"]["avg_buy_price"], 84.816333, places=5)
        self.assertEqual((by_id["s1"]["profit_rate"], by_id["s1"]["total_qty_after"]), (-49.18, 135))
        self.assertEqual(by_id["s3"], {"avg_buy_price": 75.45, "profit_rate": -47.65, "total_qty_after": 135,
                                       "total_spent_after": 10185.75})
        self.assertNotIn("s4", by_id)
        # realized P&L as history computes it: amount - fee - avg * qty
        self.assertAlmostEqual(585.12 - 1.46 - by_id["s2"]["avg_buy_price"] * 16, -623.54, places=2)
        self.assertAlmostEqual(554.4 - 1.39 - by_id["s3"]["avg_buy_price"] * 14, -503.29, places=2)

    def test_apply_needs_the_exact_phrase_and_backs_up(self):
        _db(self.path)
        plan = self.plan()
        with self.assertRaises(SystemExit):
            repair.apply(self.path, plan, "wrong", self.tmp.name)
        self.assertEqual(self.plan()["rows"][1]["current"]["avg_buy_price"], 33.03873)
        backup = repair.apply(self.path, plan, repair.confirm_phrase(plan), self.tmp.name)
        saved = json.loads(pathlib.Path(backup).read_text(encoding="utf-8"))
        self.assertEqual({r["id"]: r["avg_buy_price"] for r in saved["rows"]},
                         {"s1": 43.760645, "s2": 33.03873, "s3": 33.03873})
        after = self.plan()
        self.assertEqual(after["rows"][1]["current"]["avg_buy_price"], 75.45)
        self.assertNotEqual(repair.confirm_phrase(after), repair.confirm_phrase(plan))

    def test_refuses_ambiguous_events_and_closed_cycles(self):
        _db(self.path, sell2_events=2)
        self.assertTrue(any("이벤트가 2개" in r for r in self.plan()["refusals"]))
        with self.assertRaises(SystemExit):
            repair.apply(self.path, self.plan(), repair.confirm_phrase(self.plan()), self.tmp.name)

        other = str(pathlib.Path(self.tmp.name) / "closed.db")
        _db(other, cycle_status="COMPLETED")
        self.path = other
        self.assertTrue(any("사이클 상태" in r for r in self.plan()["refusals"]))


if __name__ == "__main__":
    unittest.main()
