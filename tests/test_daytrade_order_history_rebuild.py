"""The order history must not keep lots the broker no longer holds.

_state_order_open_position rebuilds the open lot from state["orders"]. It
counted every BUY by its requested qty from the first row on, so lots that
left the account without a sell row stayed "open" forever. PAPER on
2026-12-02: 114800 rebuilt 1317 shares (11-13 BUY1, never sold: the mock
account was rejected from 11-16), EMBJ 5, QNT 13, AMD 1, BW 137 (11-11 buys
the account reset dropped), AVEX 44 and HUBS 2 (buys that expired unfilled).

That phantom lot switched off the re-adoption grace (12-02: the same 1329
share sell went out three more times) and made broker sync adopt a balance as
a managed position even with daytrade_adopt_broker_positions=false, so a
holding of the user's own could be sold by the day-trade exits.

The history is closed only by a fill of ours that sold everything, or by
successful balance reads that leave the symbol out for 30 minutes in a row:
one read can miss a real holding, and closing on it would leave that holding
unmanaged with adoption off (order-safety review).

Offline only: no broker connection, no orders.
"""
import copy
import datetime
import unittest
from unittest.mock import Mock

from test_daytrade_engine_regressions import _engine_with_state as _harness_engine

START = datetime.datetime(2026, 12, 3, 10, 0, 0)
NOW = "2026-12-03 10:00:00"
LAG = 1800

# 114800's order history in the PAPER state on 2026-12-02.
ORPHAN_114800 = [
    {"timestamp": "2026-11-10 10:13:24", "action": "BUY1", "qty": 1262, "price": 1300.0, "status": "FILLED", "filled_qty": 1262, "order_no": "0000016855"},
    {"timestamp": "2026-11-10 11:15:10", "action": "SELL_FULL", "qty": 1262, "price": 1284.0, "status": "FILLED", "filled_qty": 1262, "order_no": "0000022000"},
    {"timestamp": "2026-11-12 14:11:14", "action": "BUY1", "qty": 1300, "price": 1262.0, "status": "FILLED", "filled_qty": 1300, "order_no": "0000037205"},
    {"timestamp": "2026-11-12 15:10:06", "action": "SELL_FULL", "qty": 1300, "price": 1259.0, "status": "FILLED", "filled_qty": 1300, "order_no": "0000042174"},
    {"timestamp": "2026-11-13 11:59:38", "action": "BUY1", "qty": 1317, "price": 1246.0, "status": "FILLED", "filled_qty": 1317, "order_no": "0000021546"},
    {"timestamp": "2026-12-02 11:55:26", "action": "BUY1", "qty": 1329, "price": 1235.0, "status": "FILLED", "filled_qty": 1329, "order_no": "0000024164"},
    {"timestamp": "2026-12-02 15:11:14", "action": "SELL_FULL", "qty": 1329, "price": 1237.0, "status": "FILLED", "filled_qty": 1329, "order_no": "0000034852"},
]
# The same symbol bought later outside the day-trade engine.
OWN_114800 = [{"symbol": "114800", "name": "KODEX 인버스", "qty": 1329, "avg_price": 1234.0,
               "purchase_amount": 1329 * 1234.0, "current_price": 1237.0}]
HELD_233740 = [{"symbol": "233740", "name": "test", "qty": 717, "avg_price": 6855.0, "current_price": 6860.0}]
ADOPT_OFF = {"daytrade_adopt_broker_positions": "false"}


def _engine_with_state(state_map, holdings, configs=None):
    """Harness engine on a clock that _advance moves."""
    engine, store = _harness_engine(state_map, holdings, configs=configs)
    engine.test_now = START
    engine._now = lambda: engine.test_now
    engine._timestamp = lambda: engine.test_now.strftime("%Y-%m-%d %H:%M:%S")
    engine._infinite_buy_symbols = lambda: set()
    return engine, store


def _advance(engine, seconds):
    engine.test_now = engine.test_now + datetime.timedelta(seconds=seconds)


def _balance(engine, holdings):
    engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": copy.deepcopy(holdings)}


def _flat(symbol, orders, market="KS", **extra):
    row = {"symbol": symbol, "market": market, "strategy_id": "paper_regime_trend", "position_qty": 0,
           "avg_price": 0.0, "orders": copy.deepcopy(orders)}
    row.update(extra)
    return row


def _rebuilt(engine, state):
    return engine._state_order_open_position(state)["qty"]


class FilledQuantityTests(unittest.TestCase):
    def setUp(self):
        self.engine, _ = _engine_with_state({}, [])

    def test_an_expired_unfilled_buy_holds_nothing(self):
        avex = [{"timestamp": "2026-11-12 23:40:32", "action": "BUY", "qty": 44, "price": 10.0,
                 "status": "EXPIRED_UNVERIFIED", "filled_qty": 0, "order_no": "0000045181"}]
        self.assertEqual(_rebuilt(self.engine, _flat("AVEX", avex, market="US")), 0)

    def test_an_unconfirmed_sell_still_counts_in_full(self):
        # ASPN (PAPER): the closing sell expired without fill evidence.
        aspn = [{"timestamp": "2026-11-12 05:55:25", "action": "BUY", "qty": 57, "price": 6.375,
                 "status": "FILLED", "filled_qty": 57, "order_no": "0000032118"},
                {"timestamp": "2026-11-12 05:56:29", "action": "SELL_FULL", "qty": 57, "price": 6.37,
                 "status": "EXPIRED_UNVERIFIED", "filled_qty": 0, "order_no": "0000032134"}]
        self.assertEqual(_rebuilt(self.engine, _flat("ASPN", aspn, market="US")), 0)

    def test_a_partly_filled_buy_and_sell_count_their_fills(self):
        rows = [{"timestamp": "2026-12-03 09:40:00", "action": "BUY1", "qty": 100, "price": 1000.0,
                 "status": "FILLED", "filled_qty": 60, "order_no": "1"},
                {"timestamp": "2026-12-03 09:50:00", "action": "SELL_FULL", "qty": 60, "price": 1010.0,
                 "status": "FILLED", "filled_qty": 20, "order_no": "2"}]
        self.assertEqual(_rebuilt(self.engine, _flat("AAA", rows)), 40)

    def test_rows_without_status_or_fill_keep_their_requested_qty(self):
        rows = [{"timestamp": "2026-12-01 09:40:00", "action": "BUY1", "qty": 30, "price": 1000.0},
                {"timestamp": "2026-12-03 09:40:00", "action": "BUY2", "qty": 20, "price": 990.0, "status": "FILLED"}]
        self.assertEqual(_rebuilt(self.engine, _flat("AAA", rows)), 50)

    def test_the_buy_waiting_for_its_fill_counts_in_full(self):
        rows = [{"timestamp": "2026-12-03 09:59:00", "action": "BUY1", "qty": 40, "price": 1000.0,
                 "status": "ACCEPTED_UNVERIFIED", "filled_qty": 0, "order_no": "0000077"}]
        state = _flat("AAA", rows, pending_buy_order_no="77", pending_buy_placed_at="2026-12-03 09:59:00",
                      position_flat_at=NOW)
        self.assertEqual(_rebuilt(self.engine, state), 40)
        state["pending_buy_order_no"] = ""
        self.assertEqual(_rebuilt(self.engine, state), 0)

    def test_an_older_row_with_the_pending_order_number_is_not_the_pending_buy(self):
        # KIS numbers orders per day: 11-13's 0000021546 may come back.
        state = _flat("114800", ORPHAN_114800, position_flat_at="2026-12-02 15:11:14",
                      pending_buy_order_no="21546", pending_buy_placed_at="2026-12-03 09:59:00")
        self.assertEqual(_rebuilt(self.engine, state), 0)


class FlatPointTests(unittest.TestCase):
    def test_orders_before_the_flat_point_are_closed(self):
        engine, _ = _engine_with_state({}, [])
        state = _flat("114800", ORPHAN_114800)
        self.assertEqual(_rebuilt(engine, state), 1317)
        state["position_flat_at"] = "2026-12-02 15:11:14"
        self.assertEqual(_rebuilt(engine, state), 0)

    def test_our_flat_exit_sets_the_flat_point_and_a_new_entry_keeps_it(self):
        engine, _ = _engine_with_state({}, [])
        state = _flat("114800", ORPHAN_114800[:-1], position_qty=0)
        engine._mark_exit_watch(state, reason="방향 추세 장마감 평탄화", action="SELL_FULL", order_no="0000034852")
        engine._append_order(state, "SELL_FULL", 1329, 1237.0, {"order_no": "0000034852"}, status="FILLED",
                             filled_qty=1329, filled_price=1236.08)
        self.assertEqual(state["position_flat_at"], NOW)
        self.assertEqual(_rebuilt(engine, state), 0)

        _advance(engine, 60)
        engine._append_order(state, "BUY1", 500, 1240.0, {"order_no": "2"}, status="FILLED", filled_qty=500)
        self.assertEqual(state["position_flat_at"], NOW)
        self.assertEqual(state["flat_after_exit_at"], 0)  # only the re-adoption grace ends
        self.assertEqual(_rebuilt(engine, state), 500)

    def test_partial_and_unconfirmed_exits_set_no_flat_point(self):
        engine, _ = _engine_with_state({}, [])
        partial = {"position_qty": 300}
        engine._mark_exit_watch(partial, action="SELL_PARTIAL")
        manual = {"position_qty": 0}
        engine._mark_exit_watch(manual, action="SELL_MANUAL_NOW", closed=False)
        self.assertNotIn("position_flat_at", partial)
        self.assertNotIn("position_flat_at", manual)
        self.assertIn("flat_after_exit_at", manual)  # the re-adoption grace still starts

    def _settle(self, before, filled, current):
        engine, _ = _engine_with_state({}, [])
        engine._log_execution = Mock()
        engine._trade_log_has_fill = lambda *_args, **_kwargs: False
        state = _flat("233740", [], position_qty=current, avg_price=6855.0, pending_sell_order_no="555",
                      pending_sell_type="SELL_FULL", pending_sell_qty=before, pending_sell_position_before=before,
                      pending_sell_entry_avg=6855.0, pending_sell_placed_at="2026-12-02 15:12:00")
        engine._settle_domestic_pending_sell(state, "233740", "555", {"filled_qty": filled, "filled_price": 6900.0})
        return state

    def test_a_settled_sell_closes_the_history_only_when_it_sold_everything(self):
        self.assertEqual(self._settle(before=100, filled=100, current=100)["position_flat_at"], NOW)
        # 60 of 100 filled while a balance read had already zeroed the state.
        zeroed = self._settle(before=100, filled=60, current=0)
        self.assertEqual(zeroed["position_qty"], 0)
        self.assertNotIn("position_flat_at", zeroed)


class BrokerAbsenceTests(unittest.TestCase):
    def test_a_long_absence_closes_the_orphan_lot(self):
        engine, store = _engine_with_state({"114800.KS": _flat("114800", ORPHAN_114800)}, [])
        engine._sync_broker_positions(market_filter="KS")
        state = store()["114800.KS"]
        self.assertEqual(state["broker_absent_since"], NOW)
        self.assertNotIn("position_flat_at", state)
        self.assertEqual(_rebuilt(engine, state), 1317)

        _advance(engine, LAG)
        engine._sync_broker_positions(market_filter="KS")
        state = store()["114800.KS"]
        self.assertEqual(state["position_flat_at"], NOW)
        self.assertNotIn("broker_absent_since", state)
        self.assertEqual(_rebuilt(engine, state), 0)
        self.assertEqual(state["position_qty"], 0)

    def test_adoption_off_leaves_a_later_own_holding_unmanaged(self):
        engine, store = _engine_with_state({"114800.KS": _flat("114800", ORPHAN_114800)}, [], configs=ADOPT_OFF)
        engine._sync_broker_positions(market_filter="KS")
        _advance(engine, LAG)
        engine._sync_broker_positions(market_filter="KS")
        _advance(engine, 3600)
        _balance(engine, OWN_114800)
        engine._sync_broker_positions(market_filter="KS")
        state = store()["114800.KS"]
        self.assertEqual(state["position_qty"], 0)
        self.assertTrue(state["broker_unmanaged_position"])
        self.assertEqual(state["broker_unmanaged_qty"], 1329)
        self.assertEqual(engine.active_positions(sync_broker=False, use_live_price=False, market_filter="KS"), [])

    def test_adoption_on_still_adopts_the_holding(self):
        engine, store = _engine_with_state({"114800.KS": _flat("114800", ORPHAN_114800)}, [])
        engine._sync_broker_positions(market_filter="KS")
        _advance(engine, LAG)
        engine._sync_broker_positions(market_filter="KS")
        _balance(engine, OWN_114800)
        engine._sync_broker_positions(market_filter="KS")
        state = store()["114800.KS"]
        self.assertEqual(state["position_qty"], 1329)
        self.assertEqual(state["avg_price"], 1234.0)

    def test_one_read_missing_an_old_holding_closes_nothing(self):
        # Review S1: held since 09:00; a successful read at 10:00 leaves it
        # out, the read 30 s later lists it again. Adoption off.
        bought = [{"timestamp": "2026-12-03 09:00:00", "action": "BUY1", "qty": 717, "price": 6855.0,
                   "status": "FILLED", "filled_qty": 717, "order_no": "1"}]
        state = _flat("233740", bought, position_qty=717, avg_price=6855.0, buy1_used=True)
        engine, store = _engine_with_state({"233740.KS": state}, [], configs=ADOPT_OFF)
        engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 0)

        _advance(engine, 30)
        _balance(engine, HELD_233740)
        engine._sync_broker_positions(market_filter="KS")
        state = store()["233740.KS"]
        self.assertEqual(state["position_qty"], 717)
        self.assertEqual(state["avg_price"], 6855.0)
        self.assertTrue(state["buy1_used"])
        self.assertFalse(state["broker_unmanaged_position"])
        self.assertNotIn("broker_absent_since", state)
        self.assertNotIn("position_flat_at", state)

    def test_a_us_buy_placed_long_before_its_fill_survives_one_missing_read(self):
        # Review S3: the row carries the 09:00 placement time; the fill was
        # settled at 09:59 and the 10:00 read lags it.
        bought = [{"timestamp": "2026-12-03 09:00:00", "action": "BUY", "qty": 10, "price": 50.0,
                   "status": "FILLED", "filled_qty": 10, "order_no": "0000040001"}]
        state = _flat("AIL", bought, market="US", position_qty=10, avg_price=50.0, buy1_used=True)
        engine, store = _engine_with_state({"AIL.US": state}, [], configs=ADOPT_OFF)
        engine._sync_broker_positions(market_filter="US")
        _advance(engine, 30)
        engine.struct.kis_api.overseas_holdings = [{"symbol": "AIL", "qty": 10, "avg_price": 50.0, "current_price": 50.5}]
        engine._sync_broker_positions(market_filter="US")
        self.assertEqual(store()["AIL.US"]["position_qty"], 10)
        self.assertFalse(store()["AIL.US"]["broker_unmanaged_position"])

    def test_an_interrupted_absence_starts_over(self):
        engine, store = _engine_with_state({"114800.KS": _flat("114800", ORPHAN_114800)}, [])
        engine._sync_broker_positions(market_filter="KS")
        _advance(engine, 600)
        _balance(engine, OWN_114800)
        engine._sync_broker_positions(market_filter="KS")
        self.assertNotIn("broker_absent_since", store()["114800.KS"])

        _advance(engine, 600)
        _balance(engine, [])
        engine._sync_broker_positions(market_filter="KS")
        _advance(engine, LAG - 60)
        engine._sync_broker_positions(market_filter="KS")
        state = store()["114800.KS"]
        self.assertNotIn("position_flat_at", state)
        self.assertEqual(state["broker_absent_since"], "2026-12-03 10:20:00")

    def test_a_pending_buy_keeps_its_history_open(self):
        rows = ORPHAN_114800 + [{"timestamp": "2026-12-03 09:00:00", "action": "BUY1", "qty": 40, "price": 1240.0,
                                 "status": "ACCEPTED_UNVERIFIED", "filled_qty": 0, "order_no": "0000099"}]
        state = _flat("114800", rows, pending_buy_order_no="99", pending_buy_placed_at="2026-12-03 09:00:00")
        engine, store = _engine_with_state({"114800.KS": state}, [])
        for _ in range(3):
            engine._sync_broker_positions(market_filter="KS")
            _advance(engine, LAG)
        self.assertNotIn("position_flat_at", store()["114800.KS"])
        self.assertNotIn("broker_absent_since", store()["114800.KS"])

    def test_failed_balance_reads_close_nothing(self):
        engine, store = _engine_with_state({"114800.KS": _flat("114800", ORPHAN_114800)}, [])
        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": [], "holdings_ok": False}
        for _ in range(3):
            engine._sync_broker_positions(market_filter="KS")
            _advance(engine, LAG)
        self.assertNotIn("position_flat_at", store()["114800.KS"])
        self.assertNotIn("broker_absent_since", store()["114800.KS"])

    def test_failed_us_balance_reads_close_nothing(self):
        embj = [{"timestamp": "2026-11-11 00:51:37", "action": "BUY1", "qty": 5, "price": 20.0,
                 "status": "FILLED", "filled_qty": 5, "order_no": "0000039389"}]
        engine, store = _engine_with_state({"EMBJ.US": _flat("EMBJ", embj, market="US")}, [])
        engine.struct.kis_api.get_balance = Mock(side_effect=RuntimeError("NASD 잔고 조회 실패"))
        for _ in range(3):
            engine._sync_broker_positions(market_filter="US")
            _advance(engine, LAG)
        self.assertNotIn("broker_absent_since", store()["EMBJ.US"])
        self.assertEqual(_rebuilt(engine, store()["EMBJ.US"]), 5)

    def test_us_orphans_close_on_us_reads_only(self):
        embj = [{"timestamp": "2026-11-11 00:51:37", "action": "BUY1", "qty": 5, "price": 20.0,
                 "status": "FILLED", "filled_qty": 5, "order_no": "0000039389"}]
        engine, store = _engine_with_state({"EMBJ.US": _flat("EMBJ", embj, market="US")}, [])
        engine._sync_broker_positions(market_filter="KS")
        _advance(engine, LAG)
        engine._sync_broker_positions(market_filter="KS")
        self.assertNotIn("broker_absent_since", store()["EMBJ.US"])
        engine._sync_broker_positions(market_filter="US")
        _advance(engine, LAG)
        engine._sync_broker_positions(market_filter="US")
        self.assertEqual(_rebuilt(engine, store()["EMBJ.US"]), 0)


if __name__ == "__main__":
    unittest.main()
