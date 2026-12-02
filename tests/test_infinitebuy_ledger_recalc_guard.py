"""11-28 LIVE SOXL cycle #2: the ledger rebuild must not overwrite a cycle whose
history cannot explain the holding.

Cycle #2 was created by an external buy on 11/17 while 134 shares were already
held. Its rows (BUY 20, BUY 3, BUY 8, SELL 30, BUY 30, SELL 16) add up to 15
shares and never go below zero, so the oversold guard stayed quiet. After the
11/27 sell synced, the rebuild set the cycle to 15 shares and rewrote the sells
at a ledger-only average (33.04, +10.41%) while the broker held 149 and the
fill event recorded -$623.54 at FireGate's 75.45. History and the dashboard
compute realized P&L from those rows."""
import datetime
import json
import unittest

import test_infinitebuy_loc_schedule_regressions as base
from test_firegate_cycle_guards import SOXL_LOCAL, _engine

engine_module = base.engine_module


def _row(rid, action, qty, price, day, *, avg, qty_after, commission=0.0):
    return {"id": rid, "cycle_id": "c1", "symbol": "SOXL", "action": action, "status": "FILLED",
            "order_type": "EXTERNAL", "filled_qty": qty, "filled_price": price,
            "filled_amount": round(qty * price, 2), "commission": commission, "trade_date": day,
            "created": f"{day} 03:00:00", "avg_buy_price": avg, "total_qty_after": qty_after}


# As the fills recorded them (execute_buy / execute_partial_sell on the aligned cycle).
CYCLE2_ROWS = [
    _row("b1", "BUY", 20, 49.07, "2026-11-17", avg=80.10, qty_after=154, commission=2.45),
    _row("b2", "BUY", 3, 35.88, "2026-11-20", avg=79.31, qty_after=157, commission=0.27),
    _row("b3", "BUY", 8, 33.02, "2026-11-20", avg=77.07, qty_after=165, commission=0.66),
    _row("s1", "SELL", 30, 43.21, "2026-11-23", avg=84.8163, qty_after=135, commission=3.24),
    _row("b4", "BUY", 30, 32.60, "2026-11-24", avg=75.45, qty_after=165, commission=2.44),
    _row("s2", "SELL", 16, 36.57, "2026-11-27", avg=75.45, qty_after=149, commission=1.46),
]
CYCLE2 = {**SOXL_LOCAL, "status": "ACTIVE", "total_qty": 149, "avg_price": 75.45, "total_spent": 11242.05,
          "t_value": 15.9, "current_round": 15}


def _ledger(rows, cycle, configs=None):
    engine, _kis, logs = _engine([dict(cycle)], configs=configs)
    engine.struct._db["cycle_trade"] = base._FakeDB([dict(r) for r in rows])
    return engine, logs


class LedgerQtyGuardTests(unittest.TestCase):
    def test_cycle2_is_not_rebuilt_from_15_shares(self):
        engine, logs = _ledger(CYCLE2_ROWS, CYCLE2)
        accepted = engine._recalc_accepted_qtys("SOXL", "c1", {"SOXL": 149})
        self.assertEqual(accepted, {"broker": 149, "cycle": 149})
        result = engine._recalculate_cycle_from_trades("c1", accepted_qtys=accepted)

        self.assertFalse(result["recalculated"])
        self.assertEqual((result["reason"], result["ledger_qty"]), ("ledger_qty_mismatch", 15))
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual((stored["total_qty"], stored["avg_price"], stored["total_spent"]), (149, 75.45, 11242.05))
        rows = {r["id"]: r for r in engine._trade_db().rows()}
        self.assertEqual((rows["s2"]["avg_buy_price"], rows["s2"]["total_qty_after"]), (75.45, 149))
        self.assertEqual((rows["s1"]["avg_buy_price"], rows["s1"]["total_qty_after"]), (84.8163, 135))
        self.assertNotIn("profit_rate", rows["s2"])
        self.assertEqual([log["event_type"] for log in logs], ["CYCLE_LEDGER_INCOMPLETE"])

    def test_without_a_broker_reading_the_stored_cycle_still_guards(self):
        engine, logs = _ledger(CYCLE2_ROWS, CYCLE2)
        accepted = engine._recalc_accepted_qtys("SOXL", "c1", {})
        self.assertEqual(accepted, {"broker": None, "cycle": 149})
        self.assertEqual(engine._recalculate_cycle_from_trades("c1", accepted_qtys=accepted)["reason"],
                         "ledger_qty_mismatch")
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 149)

    def test_nothing_readable_means_no_rebuild(self):
        engine, _logs = _ledger(CYCLE2_ROWS, CYCLE2)
        result = engine._recalculate_cycle_from_trades("c1", accepted_qtys={"broker": None, "cycle": None})
        self.assertEqual(result["reason"], "ledger_qty_mismatch")
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 149)

    def test_complete_ledger_matching_the_broker_is_rebuilt(self):
        rows = [_row("b1", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0),
                _row("b2", "BUY", 5, 90.0, "2026-11-17", avg=0, qty_after=0),
                _row("s1", "SELL", 5, 120.0, "2026-11-18", avg=0, qty_after=0)]
        cycle = {**SOXL_LOCAL, "total_qty": 10, "avg_price": 1.0, "total_spent": 10.0}
        engine, logs = _ledger(rows, cycle)
        result = engine._recalculate_cycle_from_trades(
            "c1", accepted_qtys=engine._recalc_accepted_qtys("SOXL", "c1", {"SOXL": 10}))
        self.assertTrue(result["recalculated"])
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual(stored["total_qty"], 10)
        self.assertAlmostEqual(stored["avg_price"], 96.6667, places=3)
        sell = engine._trade_db().get(id="s1")
        self.assertAlmostEqual(sell["avg_buy_price"], 96.666667, places=4)
        self.assertEqual(sell["total_qty_after"], 10)
        self.assertEqual(logs, [])

    def test_earlier_fill_of_a_multi_fill_sync_matches_the_cycle(self):
        # Two LOC buys filled together; after the first, the broker already
        # shows both, but the ledger matches the cycle that execute_buy moved.
        rows = [_row("b1", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0),
                _row("b2", "BUY", 1, 90.0, "2026-11-17", avg=0, qty_after=0)]
        cycle = {**SOXL_LOCAL, "total_qty": 11}
        engine, logs = _ledger(rows, cycle)
        accepted = engine._recalc_accepted_qtys("SOXL", "c1", {"SOXL": 12})
        self.assertEqual(accepted, {"broker": 12, "cycle": 11})
        self.assertTrue(engine._recalculate_cycle_from_trades("c1", accepted_qtys=accepted)["recalculated"])
        self.assertEqual(logs, [])

    def test_row_corrected_in_place_counts_its_delta(self):
        rows = [_row("b1", "BUY", 6, 82.0, "2026-11-16", avg=0, qty_after=0)]
        cycle = {**SOXL_LOCAL, "total_qty": 5}  # moved by the old 5-share row
        engine, _logs = _ledger(rows, cycle)
        old_row = {**rows[0], "filled_qty": 5}
        delta = engine._ledger_signed_qty(rows[0]) - engine._ledger_signed_qty(old_row)
        self.assertEqual(delta, 1)
        self.assertEqual(engine._recalc_accepted_qtys("SOXL", "c1", {}, delta), {"broker": None, "cycle": 6})
        self.assertTrue(engine._recalculate_cycle_from_trades(
            "c1", accepted_qtys=engine._recalc_accepted_qtys("SOXL", "c1", {}, delta))["recalculated"])
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 6)

    def test_verified_anchor_makes_cycle2_rebuildable(self):
        anchor = json.dumps({"verified": True, "trade_id": "b1", "qty_before": 134, "avg_before": 80.0})
        engine, logs = _ledger(CYCLE2_ROWS, CYCLE2, configs={"cycle_bookkeeping_anchor:c1": anchor})
        result = engine._recalculate_cycle_from_trades(
            "c1", accepted_qtys=engine._recalc_accepted_qtys("SOXL", "c1", {"SOXL": 149}))
        self.assertTrue(result["recalculated"])
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 149)
        self.assertEqual(engine._trade_db().get(id="s2")["total_qty_after"], 149)
        self.assertEqual(logs, [])

    def test_direct_calls_without_accepted_qtys_keep_the_old_behaviour(self):
        engine, _logs = _ledger(CYCLE2_ROWS, CYCLE2)
        self.assertTrue(engine._recalculate_cycle_from_trades("c1")["recalculated"])
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 15)

    def test_signed_qty_follows_the_rebuild_rules(self):
        engine, _logs = _ledger([], CYCLE2)
        self.assertEqual(engine._ledger_signed_qty({"action": "BUY", "status": "FILLED", "filled_qty": 3}), 3)
        self.assertEqual(engine._ledger_signed_qty({"action": "SELL", "status": "", "filled_qty": 3}), -3)
        self.assertEqual(engine._ledger_signed_qty({"action": "BUY", "status": "PENDING", "filled_qty": 3}), 0)
        self.assertEqual(engine._ledger_signed_qty({"action": "BUY", "status": "FILLED", "filled_qty": 3,
                                                    "broker_order_no": "RECONCILE-1"}), 0)


class ExternalSyncPassesTheGuardTests(unittest.TestCase):
    """The 11/27 sell arriving through sync_external_cycle_trades."""

    def test_external_sell_on_cycle2_keeps_the_rows(self):
        order = {"symbol": "SOXL", "status": "FILLED", "action": "SELL", "filled_qty": 16, "filled_price": 36.57,
                 "order_price": 34.15, "order_date": "20261127", "order_time": "155900", "order_no": "0030897681",
                 "broker": "KIS"}
        cycle = {**CYCLE2, "total_qty": 165, "total_spent": 12449.25, "remaining_investment": 2550.75}
        engine, _kis, logs = base.InfiniteBuyLocScheduleRegressionTests._engine(
            None, buying_power_info={}, order_history=[order], holdings=[{"symbol": "SOXL", "qty": 149}],
            watchlist_rows=[{"id": "w1", "symbol": "SOXL", "exchange": "AMEX", "is_active": True}],
            cycle_rows=[cycle])
        for row in CYCLE2_ROWS[:-1]:
            engine._trade_db().insert(dict(row, created=datetime.datetime.strptime(row["created"], "%Y-%m-%d %H:%M:%S"),
                                           broker_order_no=f"ord-{row['id']}"))

        result = engine.sync_external_cycle_trades(lookback_days=7, symbol_filter="SOXL")

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["synced_count"], 1)
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual(stored["total_qty"], 149)
        rows = {r["broker_order_no"]: r for r in engine._trade_db().rows()}
        sell = rows["0030897681"]
        self.assertAlmostEqual(float(sell["avg_buy_price"]), 75.45, places=2)
        self.assertEqual(int(sell["total_qty_after"]), 149)
        self.assertEqual(float(rows["ord-s1"]["avg_buy_price"]), 84.8163)
        self.assertIn("CYCLE_LEDGER_INCOMPLETE", [log["event_type"] for log in logs])
        # The broker was read, so the known-short ledger is not reported as unresolved.
        self.assertFalse([u for u in result.get("unresolved", [])
                          if u.get("reason") == "ledger_unverified_without_broker_holding"])

    def _sync(self, cycle, rows, order, holdings, balance_error=False):
        engine, kis, logs = base.InfiniteBuyLocScheduleRegressionTests._engine(
            None, buying_power_info={}, order_history=[order], holdings=holdings,
            watchlist_rows=[{"id": "w1", "symbol": "SOXL", "exchange": "AMEX", "is_active": True}],
            cycle_rows=[cycle])
        for row in rows:
            engine._trade_db().insert(dict(row, created=datetime.datetime.strptime(row["created"], "%Y-%m-%d %H:%M:%S"),
                                           broker_order_no=f"ord-{row['id']}"))
        if balance_error:
            def failing_balance(*_a, **_k):
                raise RuntimeError("해외 잔고 조회 불완전")
            kis.get_balance = failing_balance
        return engine, engine.sync_external_cycle_trades(lookback_days=7, symbol_filter="SOXL"), logs

    def test_full_sell_out_still_completes_the_cycle(self):
        # Review case: complete ledger (BUY 10) but the cycle says 12 (a pull
        # wrote holdingQty); the broker sells all 10 and no longer lists SOXL.
        order = {"symbol": "SOXL", "status": "FILLED", "action": "SELL", "filled_qty": 10, "filled_price": 50.0,
                 "order_price": 50.0, "order_date": "20261127", "order_time": "155900", "order_no": "SELL-ALL",
                 "broker": "KIS"}
        cycle = {**SOXL_LOCAL, "status": "ACTIVE", "total_qty": 12, "avg_price": 40.0, "total_spent": 480.0}
        rows = [_row("b1", "BUY", 10, 40.0, "2026-11-20", avg=40.0, qty_after=10)]
        engine, result, _logs = self._sync(cycle, rows, order, holdings=[])
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual((stored["status"], stored["total_qty"]), ("COMPLETED", 0))
        self.assertEqual(result["synced_count"], 1)

    def test_failed_balance_read_keeps_the_rows_and_reports_it(self):
        order = {"symbol": "SOXL", "status": "FILLED", "action": "SELL", "filled_qty": 16, "filled_price": 36.57,
                 "order_price": 34.15, "order_date": "20261127", "order_time": "155900", "order_no": "0030897681",
                 "broker": "KIS"}
        cycle = {**CYCLE2, "total_qty": 165, "total_spent": 12449.25, "remaining_investment": 2550.75}
        engine, result, logs = self._sync(cycle, CYCLE2_ROWS[:-1], order, holdings=[], balance_error=True)
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 149)
        sell = [r for r in engine._trade_db().rows() if r.get("broker_order_no") == "0030897681"][0]
        self.assertAlmostEqual(float(sell["avg_buy_price"]), 75.45, places=2)
        self.assertEqual(result["status"], "partial_pending")
        self.assertFalse(result["verified"])
        self.assertEqual([u["reason"] for u in result["unresolved"]], ["ledger_unverified_without_broker_holding"])
        self.assertIn("CYCLE_LEDGER_INCOMPLETE", [log["event_type"] for log in logs])


if __name__ == "__main__":
    unittest.main()
