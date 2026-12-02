"""12-03: deleting a trade by hand goes through the guarded ledger rebuild.

delete_trade used its own rebuild (filled_amount in and out, no commission,
status or audit rows, no guard). On LIVE SOXL cycle #2 (rows add up to 15
shares, the broker holds 149) one delete would have set the cycle to the
ledger total, as the 11-28 sync rebuild did, and undone the sell-row repair.
"""
import unittest

import test_infinitebuy_loc_schedule_regressions as base
from test_firegate_cycle_guards import SOXL_LOCAL
from test_infinitebuy_ledger_recalc_guard import CYCLE2, CYCLE2_ROWS, _row
from test_infinitebuy_ledger_recalc_guard import _ledger as _guard_ledger


class _DeletableDB(base._FakeDB):
    def delete(self, id=None, **where):
        self._rows = [row for row in self._rows
                      if not ((id is None or row.get("id") == id) and all(row.get(k) == v for k, v in where.items()))]


def _ledger(rows, cycle, configs=None):
    engine, logs = _guard_ledger([], cycle, configs=configs)
    engine.struct._db["cycle_trade"] = _DeletableDB([dict(r) for r in rows])
    return engine, logs


def _events(logs):
    return [log["event_type"] for log in logs]


class DeleteTradeGuardTests(unittest.TestCase):
    def test_cycle2_keeps_its_holding_when_a_buy_is_deleted(self):
        engine, logs = _ledger(CYCLE2_ROWS, CYCLE2)
        result = engine.delete_trade("b4")  # 11/24 BUY 30: the ledger then oversells
        self.assertTrue(result["deleted"])
        self.assertFalse(result["recalculated"])
        self.assertEqual(result["reason"], "ledger_incomplete")
        self.assertIn("그대로 두었습니다", result["message"])
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual((stored["total_qty"], stored["avg_price"], stored["status"]), (149, 75.45, "ACTIVE"))
        rows = {r["id"]: r for r in engine._trade_db().rows()}
        self.assertNotIn("b4", rows)
        self.assertEqual((rows["s2"]["avg_buy_price"], rows["s2"]["total_qty_after"]), (75.45, 149))
        self.assertIn("TRADE_DELETE", _events(logs))

    def test_cycle2_keeps_its_holding_when_a_sell_is_deleted(self):
        engine, _logs = _ledger(CYCLE2_ROWS, CYCLE2)
        result = engine.delete_trade("s2")  # ledger 31 vs 149 before / 165 without the sell
        self.assertEqual((result["recalculated"], result["reason"]), (False, "ledger_qty_mismatch"))
        self.assertIn("31주", result["message"])
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 149)
        self.assertEqual(engine._trade_db().get(id="s1")["avg_buy_price"], 84.8163)

    def test_deleting_the_only_row_of_an_incomplete_cycle_does_not_zero_it(self):
        rows = [_row("b1", "BUY", 20, 49.07, "2026-11-17", avg=80.0, qty_after=154, commission=2.45)]
        engine, _logs = _ledger(rows, {**CYCLE2, "total_qty": 154})
        result = engine.delete_trade("b1")
        self.assertFalse(result["recalculated"])
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 154)

    def test_duplicate_that_reached_the_cycle_is_taken_out(self):
        rows = [_row("b1", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0, commission=2.5),
                _row("dup", "BUY", 5, 90.0, "2026-11-17", avg=0, qty_after=0)]
        engine, _logs = _ledger(rows, {**SOXL_LOCAL, "total_qty": 15, "avg_price": 96.83, "total_spent": 1452.5})
        result = engine.delete_trade("dup")
        self.assertTrue(result["recalculated"])
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual(stored["total_qty"], 10)
        self.assertAlmostEqual(stored["avg_price"], 100.25, places=4)  # commission included, as the fills book it
        self.assertEqual(engine._trade_db().get(id="b1")["total_qty_after"], 10)

    def test_duplicate_the_alignment_already_ignored_keeps_the_cycle_quantity(self):
        rows = [_row("b1", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0),
                _row("dup", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0)]
        engine, _logs = _ledger(rows, {**SOXL_LOCAL, "total_qty": 10, "avg_price": 100.0, "total_spent": 1000.0})
        result = engine.delete_trade("dup")
        self.assertTrue(result["recalculated"])
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 10)

    def test_completed_cycle_is_never_reopened(self):
        rows = [_row("b1", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0),
                _row("s1", "SELL", 10, 120.0, "2026-11-17", avg=0, qty_after=0)]
        cycle = {**SOXL_LOCAL, "status": "COMPLETED", "total_qty": 0, "total_spent": 0.0, "avg_price": 0.0}
        engine, _logs = _ledger(rows, cycle)
        result = engine.delete_trade("s1")  # the ledger would now hold 10 shares
        self.assertFalse(result["recalculated"])
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual((stored["status"], stored["total_qty"]), ("COMPLETED", 0))

    def test_status_is_not_changed_by_a_delete(self):
        # Three buy days on a 2-split cycle would make the shared rebuild set
        # PENDING_EXTENSION; a delete leaves PAUSED as it is.
        rows = [_row("b1", "BUY", 1, 100.0, "2026-11-16", avg=0, qty_after=0),
                _row("b2", "BUY", 1, 100.0, "2026-11-17", avg=0, qty_after=0),
                _row("b3", "BUY", 1, 100.0, "2026-11-18", avg=0, qty_after=0),
                _row("dup", "BUY", 1, 100.0, "2026-11-18", avg=0, qty_after=0)]
        cycle = {**SOXL_LOCAL, "status": "PAUSED", "division_count": 2, "total_qty": 4, "total_spent": 400.0}
        engine, _logs = _ledger(rows, cycle)
        result = engine.delete_trade("dup")
        self.assertTrue(result["recalculated"])
        stored = engine._cycle_db().get(id="c1")
        self.assertEqual((stored["status"], stored["total_qty"]), ("PAUSED", 3))

    def test_status_closed_meanwhile_is_not_written_back(self):
        # Review case: the sync worker closes the cycle while the delete's
        # rebuild is writing rows; the delete must not write ACTIVE back.
        rows = [_row("b1", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0),
                _row("dup", "BUY", 10, 100.0, "2026-11-16", avg=0, qty_after=0)]
        engine, _logs = _ledger(rows, {**SOXL_LOCAL, "total_qty": 10, "total_spent": 1000.0})
        trade_db = engine._trade_db()
        original_update = trade_db.update

        def update_and_close(data, id=None, **where):
            engine._cycle_db().update({"status": "COMPLETED"}, id="c1")
            return original_update(data, id=id, **where)

        trade_db.update = update_and_close
        result = engine.delete_trade("dup")
        self.assertTrue(result["recalculated"])
        self.assertEqual(engine._cycle_db().get(id="c1")["status"], "COMPLETED")

    def test_rebuild_error_still_reports_the_deleted_row(self):
        engine, _logs = _ledger(CYCLE2_ROWS, CYCLE2)

        def broken(*_a, **_k):
            raise RuntimeError("boom")

        engine._recalculate_cycle_from_trades = broken
        result = engine.delete_trade("s2")
        self.assertEqual((result["deleted"], result["recalculated"], result["reason"]),
                         (True, False, "recalculation_error"))
        self.assertIsNone(engine._trade_db().get(id="s2"))

    def test_trade_without_a_cycle_is_just_deleted(self):
        engine, _logs = _ledger([dict(_row("x", "BUY", 1, 1.0, "2026-11-16", avg=0, qty_after=0), cycle_id="")],
                                CYCLE2)
        result = engine.delete_trade("x")
        self.assertEqual((result["deleted"], result["recalculated"]), (True, False))
        self.assertEqual(engine._cycle_db().get(id="c1")["total_qty"], 149)

    def test_unknown_trade_raises(self):
        engine, _logs = _ledger(CYCLE2_ROWS, CYCLE2)
        with self.assertRaises(Exception):
            engine.delete_trade("missing")


if __name__ == "__main__":
    unittest.main()
