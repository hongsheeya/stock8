"""A stale balance read right after our own exit must not resurrect the position.

2026-10-14 PAPER: 233740 SELL_FULL filled at 09:39:02, then the exit watch
re-sent the 717-share sell four times until 09:40:50 ("모의투자 잔고내역이
없습니다"); 079650 did the same after its stop-loss. The cached balance still
listed the sold shares and broker adoption put them back.

2026-12-02 PAPER: 114800 SELL_FULL (방향 추세 장마감 평탄화) filled 1329 shares
at 15:11:11, then the exit watch re-sent the same market sell at 15:11:48,
15:12:45 and 15:13:22. The grace above never applied: the order history kept
an 11-13 BUY1 of 1317 shares that was never sold (the mock account was
rejected 11-16), so the rebuilt quantity stayed 1317 and the lagging balance
was adopted again.
"""
import copy
import time
import unittest
from unittest.mock import Mock

from test_daytrade_engine_regressions import _engine_with_state, daytrade_engine


SOLD = [{"symbol": "233740", "name": "test", "qty": 717, "avg_price": 6855.0, "current_price": 7020.0}]

# 114800's order history in the PAPER state on 2026-12-02 (fields the rebuild reads).
ORPHAN_ORDERS = [
    {"timestamp": "2026-11-10 10:13:24", "action": "BUY1", "qty": 1262, "price": 1300.0, "status": "FILLED"},
    {"timestamp": "2026-11-10 11:15:10", "action": "SELL_FULL", "qty": 1262, "price": 1284.0, "status": "FILLED"},
    {"timestamp": "2026-11-12 14:11:14", "action": "BUY1", "qty": 1300, "price": 1262.0, "status": "FILLED"},
    {"timestamp": "2026-11-12 15:10:06", "action": "SELL_FULL", "qty": 1300, "price": 1259.0, "status": "FILLED"},
    {"timestamp": "2026-11-13 11:59:38", "action": "BUY1", "qty": 1317, "price": 1246.0, "status": "FILLED"},
    {"timestamp": "2026-12-02 11:55:26", "action": "BUY1", "qty": 1329, "price": 1235.0, "status": "FILLED"},
    {"timestamp": "2026-12-02 15:11:14", "action": "SELL_FULL", "qty": 1329, "price": 1237.0, "status": "FILLED"},
]
# The balance read after that fill still listed the sold lot.
LAGGING_BALANCE = [{"symbol": "114800", "name": "KODEX 인버스", "qty": 1329, "avg_price": 1234.0,
                    "purchase_amount": 1329 * 1234.0, "current_price": 1237.0}]


def _flat_state(seconds_since_exit):
    return {"233740.KS": {"symbol": "233740", "market": "KS", "position_qty": 0, "avg_price": 0.0,
                          "strategy_id": "vrev", "last_exit_action": "SELL_FULL",
                          "flat_after_exit_at": time.time() - seconds_since_exit}}


def _flat_with_orphan_history(seconds_since_exit):
    return {"114800.KS": {"symbol": "114800", "market": "KS", "position_qty": 0, "avg_price": 0.0,
                          "strategy_id": "paper_regime_trend", "last_exit_action": "SELL_FULL",
                          "flat_after_exit_at": time.time() - seconds_since_exit,
                          "orders": copy.deepcopy(ORPHAN_ORDERS)}}


class ExitReadoptionTests(unittest.TestCase):
    def test_stale_balance_right_after_exit_does_not_readopt(self):
        engine, store = _engine_with_state(_flat_state(10), SOLD)
        engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 0)

    def test_position_still_held_after_the_grace_is_adopted(self):
        grace = daytrade_engine._READOPT_GRACE_SEC
        engine, store = _engine_with_state(_flat_state(grace + 20), SOLD)
        engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 717)

    def test_only_a_flat_exit_starts_the_grace(self):
        engine, _ = _engine_with_state({}, [])
        flat = {"position_qty": 0}
        engine._mark_exit_watch(flat, reason="목표 달성", action="SELL_FULL", order_no="1")
        self.assertGreater(flat["flat_after_exit_at"], time.time() - 5)

        partial = {"position_qty": 300}
        engine._mark_exit_watch(partial, action="SELL_PARTIAL")
        settings = {"position_qty": 0}
        engine._mark_exit_watch(settings, reason="자동청산 감시 설정을 갱신했습니다.")
        self.assertNotIn("flat_after_exit_at", partial)
        self.assertNotIn("flat_after_exit_at", settings)

    def test_only_a_new_entry_ends_the_grace(self):
        engine, _ = _engine_with_state({}, [])
        state = _flat_state(40)["233740.KS"]
        engine._append_order(state, "SELL_FULL", 717, 7020.0, {"order_no": "1"}, status="FILLED")
        self.assertGreater(state["flat_after_exit_at"], 0)
        engine._append_order(state, "BUY1", 700, 7000.0, {"order_no": "2"}, status="ACCEPTED_UNVERIFIED")
        self.assertEqual(state["flat_after_exit_at"], 0)

    def test_reentry_inside_the_grace_is_adopted_after_a_lagging_zero(self):
        # Flat exit, re-entry 40 s later, then a balance read that does not
        # list the new buy yet zeroes the state: the next read that does list
        # it must be adopted at once, not after the grace.
        engine, store = _engine_with_state(_flat_state(40), [])
        state = store()["233740.KS"]
        engine._append_order(state, "BUY1", 717, 6855.0, {"order_no": "2"}, status="FILLED",
                             filled_qty=717, filled_price=6855.0)
        state.update(position_qty=717, avg_price=6855.0)
        engine._store_state(state)
        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": []}
        engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 0)

        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": copy.deepcopy(SOLD)}
        engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 717)

    def test_a_position_we_still_hold_is_synced_inside_the_grace(self):
        # Re-entered after the flat exit: the grace is only for a flat state.
        state = _flat_state(25)
        state["233740.KS"].update(position_qty=717, avg_price=6900.0)
        engine, store = _engine_with_state(state, SOLD)
        engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 717)
        self.assertEqual(store()["233740.KS"]["avg_price"], 6855.0)


class OrphanOrderHistoryTests(unittest.TestCase):
    def test_the_history_still_rebuilds_the_unsold_lot(self):
        engine, _ = _engine_with_state({}, [])
        self.assertEqual(engine._state_order_open_position({"orders": ORPHAN_ORDERS})["qty"], 1317)

    def test_orphan_buy_does_not_cancel_the_grace(self):
        engine, store = _engine_with_state(_flat_with_orphan_history(25), LAGGING_BALANCE)
        positions = engine.active_positions(use_live_price=False, market_filter="KS")
        self.assertEqual(store()["114800.KS"]["position_qty"], 0)
        self.assertEqual(store()["114800.KS"]["avg_price"], 0.0)
        self.assertEqual(positions, [])

    def test_exit_watch_sends_no_sell_for_the_lagging_balance(self):
        engine, store = _engine_with_state(_flat_with_orphan_history(25), LAGGING_BALANCE)
        engine._hard_locked = lambda: False
        engine._daytrade_market_open = lambda market: True
        engine._sync_unwatched_domestic_pending = lambda: None
        engine._append_runtime_log = lambda *_args, **_kwargs: None
        engine.shared_budget_status = lambda **_kwargs: {"total_seed_krw": 10 ** 12}
        engine.execute_live = Mock(side_effect=AssertionError("exit watch tried to sell"))
        broker = Mock()
        engine._broker = lambda: broker

        result = engine.kr_execute_exit_watch(requested_seed=5000000)

        engine.execute_live.assert_not_called()
        broker.sell_domestic_order.assert_not_called()
        self.assertEqual(result["watched_count"], 0)
        self.assertEqual(store()["114800.KS"]["position_qty"], 0)

    def test_a_lot_still_held_after_the_grace_is_adopted(self):
        grace = daytrade_engine._READOPT_GRACE_SEC
        engine, store = _engine_with_state(_flat_with_orphan_history(grace + 20), LAGGING_BALANCE)
        engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["114800.KS"]["position_qty"], 1329)
        self.assertEqual(store()["114800.KS"]["avg_price"], 1234.0)


if __name__ == "__main__":
    unittest.main()
