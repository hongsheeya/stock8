"""Domestic holdings the engine never bought must not be day-traded.

12-05 order-safety review: the LIVE day-trade ledger held 000660 (3 shares,
avg 1,621,600) and 005930 (13 shares, avg 276,576.92) with strategy vrev,
buy1_used=True, broker_unmanaged_position=False and no order rows: broker
sync had adopted the user's own shares (daytrade_adopt_broker_positions
defaults to true). From then on max(prev_qty, rebuilt_qty) kept them in the
managed branch, so even turning adoption off left them there. Only the LIVE
default lock kept the exit watch (stop-loss 1.5%, 15:10 close rule) from
selling them; one unlock confirmation would have released them.

Now a domestic balance the engine has no order evidence for is shown as the
user's own (position_qty=0, broker_unmanaged_*) unless adoption is allowed
(PAPER, unlocked symbols only). The exit watch, add-on buys, the seed, the
slots and the daily loss leave it out, a new buy of that symbol is refused,
and unlocking it shows what the ledger holds.

Offline only: no broker connection, no orders. Nothing under data/ is read
or written.
"""
import copy
import datetime
import importlib.util
import json
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_daytrade_engine_regressions import _StrategyStub, _engine_with_state, daytrade_engine

ROOT = Path(__file__).resolve().parents[1]
_policy_spec = importlib.util.spec_from_file_location("order_policy_adopted_test", ROOT / "src/portal/trading/model/order_policy.py")
order_policy = importlib.util.module_from_spec(_policy_spec)
_policy_spec.loader.exec_module(order_policy)


def _ledger_row(symbol, name, qty, avg, last):
    """A row as broker adoption left it in the LIVE ledger on 12-04."""
    return {"symbol": symbol, "market": "KS", "name": name, "strategy_id": "vrev", "seed": 0.0,
            "session_date": "", "first_buy_date": "", "buy1_used": True, "buy2_used": False,
            "position_qty": qty, "avg_price": avg, "realized_profit": 0.0, "manual_sell_enabled": False,
            "manual_sell_target_price": 0.0, "stop_loss_enabled": False, "stop_loss_price": 0.0,
            "halt_reason": "", "recent_errors": [], "orders": [], "last_signal": "HOLD",
            "last_exit_watch_at": "", "last_exit_action": "", "last_exit_reason": "", "last_exit_order_no": "",
            "last_manual_exit_at": "", "last_exit_price": 0.0, "carried_overnight": False,
            "updated_at": "2026-12-04 15:19:55", "pending_sell_order_no": "", "pending_sell_price": 0,
            "pending_sell_qty": 0, "pending_sell_type": "", "pending_sell_placed_at": "",
            "broker_unmanaged_position": False, "broker_unmanaged_qty": 0, "last_price": last}


LIVE_ADOPTED = {
    "000660.KS": _ledger_row("000660", "SK하이닉스", 3, 1621600.0, 1259000.0),
    "005930.KS": _ledger_row("005930", "삼성전자", 13, 276576.9231, 189900.0),
}
LIVE_BALANCE = [
    {"symbol": "000660", "name": "SK하이닉스", "qty": 3, "avg_price": 1621600.0,
     "purchase_amount": 3 * 1621600.0, "current_price": 1259000.0},
    {"symbol": "005930", "name": "삼성전자", "qty": 13, "avg_price": 276576.9231,
     "purchase_amount": 3595500.0, "current_price": 189900.0},
]
LOCKED = {"symbols": {}}  # LIVE: anything not unlocked is locked
UNLOCKED = {"symbols": {"000660": False, "005930": False, "233740": False, "122630": False}}


def _bought(symbol, qty, price, extra_orders=(), **fields):
    """A position the engine bought itself (BUY1 filled)."""
    row = {"symbol": symbol, "market": "KS", "name": symbol, "strategy_id": "vrev", "position_qty": qty,
           "avg_price": price, "buy1_used": True, "orders": [
               {"timestamp": "2026-12-04 09:40:00", "action": "BUY1", "qty": qty, "price": price,
                "status": "FILLED", "filled_qty": qty, "filled_price": price, "order_no": "0000011111"}]}
    row["orders"].extend(copy.deepcopy(list(extra_orders)))
    row.update(fields)
    return row


def _live_engine(state_map, holdings, permissions=None, configs=None):
    engine, store = _engine_with_state(state_map, holdings, configs=configs)
    engine.struct.live_data_scope = "test-scope"  # LIVE lock names; no file is touched
    engine.struct.order_policy = SimpleNamespace(read=lambda: copy.deepcopy(permissions if permissions is not None else LOCKED))
    engine.logs = []
    engine._append_runtime_log = lambda level, message, **kwargs: engine.logs.append((level, message))
    return engine, store


def _exit_watch_engine(state_map, holdings, permissions, close_window=False):
    engine, store = _live_engine(state_map, holdings, permissions)
    engine._hard_locked = lambda: False
    engine._daytrade_market_open = lambda market="KS": True
    engine._is_market_close_approaching = lambda market="KS": close_window
    engine._sync_unwatched_domestic_pending = lambda: None
    engine.check_kis_connection = lambda: {"connected": True, "is_real": True}
    # Tiny equity: counted positions would also be force-deleveraged.
    engine.shared_budget_status = lambda **kwargs: {"total_asset_krw": 1000, "source": "cache_only:test"}
    engine.broker = Mock()
    engine._broker = lambda: engine.broker
    return engine, store


def _live():
    return patch.object(daytrade_engine, "_PAPER_MODE", False)


def _paper():
    return patch.object(daytrade_engine, "_PAPER_MODE", True)


class LiveAdoptedRowsTests(unittest.TestCase):
    """The two LIVE rows as they are, on the next balance sync."""

    def test_locked_adopted_rows_become_unmanaged_on_the_next_sync(self):
        engine, store = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        for key, qty in (("000660.KS", 3), ("005930.KS", 13)):
            row = store()[key]
            self.assertEqual(row["position_qty"], 0, key)
            self.assertEqual(row["avg_price"], 0.0, key)
            self.assertTrue(row["broker_unmanaged_position"], key)
            self.assertEqual(row["broker_unmanaged_qty"], qty, key)
            self.assertFalse(row["buy1_used"], key)
            self.assertFalse(row["buy2_used"], key)
            self.assertEqual(row["orders"], [], key)
        self.assertTrue(any("엔진 주문 근거가 없는 보유 3주" in message for _level, message in engine.logs))
        self.assertTrue(any("엔진 주문 근거가 없는 보유 13주" in message for _level, message in engine.logs))

    def test_turning_adoption_off_alone_now_releases_them_too(self):
        engine, store = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, UNLOCKED,
                                     configs={"daytrade_adopt_broker_positions": "false"})
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["005930.KS"]["position_qty"], 0)
        self.assertEqual(store()["005930.KS"]["broker_unmanaged_qty"], 13)

    def test_a_second_sync_changes_nothing_more(self):
        engine, store = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
            first = store()
            engine.logs.clear()
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual({k: (v["position_qty"], v["broker_unmanaged_qty"]) for k, v in store().items()},
                         {k: (v["position_qty"], v["broker_unmanaged_qty"]) for k, v in first.items()})
        self.assertEqual(engine.logs, [])  # demotion is logged once

    def test_unlocked_adopted_rows_are_not_sold_by_the_exit_watch(self):
        # -22% / -31%: the 1.5% stop-loss would sell both, and the 15:10
        # close rule too, if the rows were still managed.
        engine, store = _exit_watch_engine(LIVE_ADOPTED, LIVE_BALANCE, UNLOCKED, close_window=True)
        engine.execute_live = Mock(side_effect=AssertionError("exit watch tried to sell the user's own shares"))
        with _live():
            result = engine.kr_execute_exit_watch(requested_seed=5000000)
        engine.execute_live.assert_not_called()
        engine.broker.sell_domestic_order.assert_not_called()
        self.assertEqual(result["watched_count"], 0)
        self.assertEqual(result["gross_exposure"], 0)
        self.assertEqual(store()["000660.KS"]["position_qty"], 0)

    def test_the_daily_loss_no_longer_counts_them(self):
        engine, _ = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        engine.shared_budget_status = lambda **kwargs: {"effective_daytrade_seed": 0}
        with _live():
            before = engine.daily_loss_status(use_live_price=False, use_cache_only=True, market="KS")
            engine._sync_broker_positions(market_filter="KS")
            after = engine.daily_loss_status(use_live_price=False, use_cache_only=True, market="KS")
        self.assertLess(before["unrealized_profit"], -2000000)  # the -225만 원 of the review
        self.assertEqual(after["unrealized_profit"], 0)
        self.assertEqual(after["tracked_symbols"], [])

    def test_a_copy_of_the_live_ledger_if_present(self):
        """Replays the real ledger read-only (skipped where it is absent)."""
        path = Path(os.environ.get("STOCK8_LIVE_LEDGER_COPY", "")) if os.environ.get("STOCK8_LIVE_LEDGER_COPY") else None
        if not path or not path.is_file():
            self.skipTest("STOCK8_LIVE_LEDGER_COPY not set")
        ledger = json.loads(path.read_text(encoding="utf-8"))
        engine, store = _live_engine(ledger, LIVE_BALANCE, LOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["000660.KS"]["broker_unmanaged_qty"], 3)
        self.assertEqual(store()["005930.KS"]["broker_unmanaged_qty"], 13)
        self.assertEqual(sum(v.get("position_qty", 0) for v in store().values()), 0)


class EngineEvidenceTests(unittest.TestCase):
    def test_a_position_the_engine_bought_stays_managed(self):
        engine, store = _live_engine({"233740.KS": _bought("233740", 10, 10000.0)},
                                     [{"symbol": "233740", "qty": 10, "avg_price": 10000.0, "current_price": 9800.0}], UNLOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        row = store()["233740.KS"]
        self.assertEqual(row["position_qty"], 10)
        self.assertFalse(row["broker_unmanaged_position"])
        self.assertTrue(row["buy1_used"])

    def test_the_exit_watch_still_stops_out_a_position_the_engine_bought(self):
        engine, _ = _exit_watch_engine({"233740.KS": _bought("233740", 10, 10000.0)},
                                       [{"symbol": "233740", "qty": 10, "avg_price": 10000.0, "current_price": 9000.0}], UNLOCKED)
        engine.execute_live = Mock(return_value={"executed": False, "submitted": True, "message": "ok",
                                                 "status": {"signal": {"action": "SELL_STOP_LOSS"}}})
        with _live():
            result = engine.kr_execute_exit_watch(requested_seed=5000000)
        self.assertEqual(result["watched_count"], 1)
        engine.execute_live.assert_called_once()
        signal = engine.execute_live.call_args.kwargs["precomputed_status"]["signal"]
        self.assertEqual(signal["action"], "SELL_STOP_LOSS")
        self.assertEqual(signal["order_qty"], 10)

    def test_a_buy_waiting_for_its_fill_is_engine_evidence(self):
        state = {"233740.KS": {"symbol": "233740", "market": "KS", "strategy_id": "vrev", "position_qty": 0,
                               "pending_buy_order_no": "77", "pending_buy_placed_at": "2026-05-26 09:59:00",
                               "orders": [{"timestamp": "2026-05-26 09:59:00", "action": "BUY1", "qty": 10,
                                           "price": 10000.0, "status": "ACCEPTED_UNVERIFIED", "order_no": "77"}]}}
        engine, store = _live_engine(state, [{"symbol": "233740", "qty": 10, "avg_price": 10000.0}], UNLOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 10)
        self.assertFalse(store()["233740.KS"]["broker_unmanaged_position"])

    def test_an_unconfirmed_stop_loss_keeps_the_position_managed(self):
        # A market stop-loss resting at the lower limit expired unfilled; the
        # KS session reset cleared pending_sell_* and LIVE runs no
        # reconciliation, so its row stays unconfirmed. The rebuild counts it
        # as sold, yet the shares are still ours and must stay watched.
        unconfirmed = [{"timestamp": "2026-12-04 14:00:00", "action": "SELL_STOP_LOSS", "qty": 10, "price": 9000.0,
                        "status": "ACCEPTED_UNVERIFIED", "filled_qty": 0, "order_no": "0000022222"}]
        state = {"233740.KS": _bought("233740", 10, 10000.0, unconfirmed)}
        engine, store = _live_engine(state, [{"symbol": "233740", "qty": 10, "avg_price": 10000.0}], UNLOCKED)
        self.assertEqual(engine._state_order_open_position(state["233740.KS"])["qty"], 0)
        self.assertEqual(engine._engine_backed_qty(state["233740.KS"]), 10)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 10)
        self.assertFalse(store()["233740.KS"]["broker_unmanaged_position"])

    def test_a_history_that_may_have_lost_its_buy_keeps_the_status_quo(self):
        # 20 kept rows, all after the last flat point: the BUY1 may be cut off.
        rows = [{"timestamp": f"2026-12-04 10:{minute:02d}:00", "action": "PRE_SELL_JACKPOT", "qty": 10,
                 "price": 10200.0, "status": "CANCELLED", "filled_qty": 0, "order_no": str(1000 + minute)}
                for minute in range(20)]
        state = {"233740.KS": {"symbol": "233740", "market": "KS", "strategy_id": "vrev", "position_qty": 10,
                               "avg_price": 10000.0, "buy1_used": True, "orders": rows}}
        engine, store = _live_engine(state, [{"symbol": "233740", "qty": 10, "avg_price": 10000.0}], UNLOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 10)
        # A row from before the flat point proves the list is whole.
        state["233740.KS"]["position_flat_at"] = "2026-12-04 10:05:00"
        engine, store = _live_engine(state, [{"symbol": "233740", "qty": 10, "avg_price": 10000.0}], UNLOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 0)
        self.assertEqual(store()["233740.KS"]["broker_unmanaged_qty"], 10)


class ExistingSafeguardTests(unittest.TestCase):
    SOLD = [{"timestamp": "2026-12-04 09:40:00", "action": "BUY1", "qty": 717, "price": 6855.0,
             "status": "FILLED", "filled_qty": 717, "order_no": "1"},
            {"timestamp": "2026-12-04 10:20:00", "action": "SELL_FULL", "qty": 717, "price": 7020.0,
             "status": "FILLED", "filled_qty": 717, "order_no": "2"}]
    LAGGING = [{"symbol": "233740", "name": "test", "qty": 717, "avg_price": 6855.0, "current_price": 7020.0}]

    def _flat(self, seconds_since_exit):
        return {"233740.KS": {"symbol": "233740", "market": "KS", "strategy_id": "vrev", "position_qty": 0,
                              "avg_price": 0.0, "orders": copy.deepcopy(self.SOLD), "last_exit_action": "SELL_FULL",
                              "position_flat_at": "2026-12-04 10:20:00",
                              "flat_after_exit_at": time.time() - seconds_since_exit}}

    def test_the_readoption_grace_still_holds_right_after_our_exit(self):
        engine, store = _live_engine(self._flat(10), self.LAGGING, UNLOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        row = store()["233740.KS"]
        self.assertEqual(row["position_qty"], 0)
        self.assertFalse(row.get("broker_unmanaged_position", False))

    def test_after_the_grace_a_lagging_balance_is_shown_not_resold(self):
        grace = daytrade_engine._READOPT_GRACE_SEC
        engine, store = _exit_watch_engine(self._flat(grace + 20), self.LAGGING, UNLOCKED)
        engine.execute_live = Mock(side_effect=AssertionError("re-sold shares our fill already sold"))
        with _live():
            result = engine.kr_execute_exit_watch(requested_seed=5000000)
        engine.execute_live.assert_not_called()
        self.assertEqual(result["watched_count"], 0)
        self.assertEqual(store()["233740.KS"]["broker_unmanaged_qty"], 717)

    def test_paper_keeps_adopting_after_the_grace(self):
        # PAPER (unlocked, adoption on) keeps the 10-14 behaviour.
        grace = daytrade_engine._READOPT_GRACE_SEC
        engine, store = _live_engine(self._flat(grace + 20), self.LAGGING, UNLOCKED)
        with _paper():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 717)

    def test_a_failed_balance_read_leaves_the_ledger_alone(self):
        engine, store = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": [], "holdings_ok": False}
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store(), LIVE_ADOPTED)

        def broken(use_cache_only=False):
            raise RuntimeError("EGW00201 rate limited")
        engine._fetch_kis_balance_raw = broken
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store(), LIVE_ADOPTED)

    def test_the_users_mark_goes_after_the_balance_leaves_the_shares_out_long_enough(self):
        # 12-05 review C3: one read can miss a holding, and the mark is what
        # refuses a buy; it goes after _FLAT_HISTORY_LAG_SEC of absence.
        engine, store = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
            engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": copy.deepcopy(LIVE_BALANCE[:1])}
            engine._sync_broker_positions(market_filter="KS")
            row = store()["005930.KS"]
            self.assertTrue(row["broker_unmanaged_position"])
            self.assertEqual(row["broker_unmanaged_qty"], 13)
            self.assertEqual(row["broker_unmanaged_absent_since"], "2026-05-26 10:00:00")
            # Listed again: the absence starts over.
            engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": copy.deepcopy(LIVE_BALANCE)}
            engine._sync_broker_positions(market_filter="KS")
            self.assertNotIn("broker_unmanaged_absent_since", store()["005930.KS"])
            # Left out since 09:00 (now 10:00, lag 30 min): cleared.
            engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": copy.deepcopy(LIVE_BALANCE[:1])}
            ledger = store()
            ledger["005930.KS"]["broker_unmanaged_absent_since"] = "2026-05-26 09:00:00"
            engine._save_state_map(ledger)
            engine._sync_broker_positions(market_filter="KS")
        self.assertTrue(store()["000660.KS"]["broker_unmanaged_position"])
        self.assertFalse(store()["005930.KS"]["broker_unmanaged_position"])
        self.assertEqual(store()["005930.KS"]["broker_unmanaged_qty"], 0)
        self.assertNotIn("broker_unmanaged_absent_since", store()["005930.KS"])

    def test_infinite_buy_symbols_are_still_left_out(self):
        engine, store = _live_engine({}, [], UNLOCKED)
        engine._infinite_buy_symbols = lambda: {"SOXL"}
        engine.struct.kis_api.overseas_holdings = [{"symbol": "SOXL", "qty": 50, "avg_price": 20.0}]
        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": []}
        with _live():
            engine._sync_broker_positions()
        self.assertNotIn("SOXL.US", store())


class PaperAdoptionTests(unittest.TestCase):
    BALANCE = [{"symbol": "005930", "qty": 13, "avg_price": 276576.9231, "current_price": 189900.0}]

    def test_paper_unlocked_symbols_are_adopted_as_before(self):
        engine, store = _engine_with_state({}, self.BALANCE)  # no order policy wired
        with _paper():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["005930.KS"]["position_qty"], 13)
        self.assertFalse(store()["005930.KS"]["broker_unmanaged_position"])

    def test_paper_locked_symbols_are_not_adopted(self):
        engine, store = _live_engine({}, self.BALANCE, {"symbols": {"005930": True}})
        with _paper():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["005930.KS"]["position_qty"], 0)
        self.assertEqual(store()["005930.KS"]["broker_unmanaged_qty"], 13)

    def test_paper_policy_read_failure_is_treated_as_locked(self):
        engine, store = _live_engine({}, self.BALANCE)

        def broken():
            raise RuntimeError("주문 권한 데이터 오류")
        engine.struct.order_policy = SimpleNamespace(read=broken)
        with _paper():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["005930.KS"]["position_qty"], 0)
        self.assertTrue(store()["005930.KS"]["broker_unmanaged_position"])


class EntryAndBudgetTests(unittest.TestCase):
    def _buy_status(self, state):
        return {"symbol": "005930", "market": "KS", "name": "삼성전자", "state": state, "profile": {},
                "runtime": {"risk_status": "SAFE", "issues": [], "warnings": []},
                "signal": {"action": "BUY1", "order_qty": 5, "current_price": 189900.0,
                           "reason": "V-REV 1차 눌림 매수 조건 충족", "price_source": "kis_quote"}}

    def _order_engine(self, state_map, holdings=LIVE_BALANCE):
        engine, store = _live_engine(state_map, holdings, UNLOCKED)
        engine._order_blocked_reason = lambda *args, **kwargs: ""
        engine.broker = Mock()
        engine._broker = lambda: engine.broker
        engine._submit_order = Mock(side_effect=RuntimeError("order path reached"))
        # The order path's error handler re-reads the signal.
        engine.signal_status = lambda *args, **kwargs: {"signal": {}, "runtime": {}, "state": {}}
        return engine, store

    def _run(self, engine, store):
        state = store()["005930.KS"]
        try:
            with patch.object(_StrategyStub, "daytrade_entry_issue", lambda self, symbol: "", create=True):
                return engine._execute_live_locked("005930", "KS", 1000000, "삼성전자", "vrev", False, True, False,
                                                   None, "", 0, self._buy_status(state))
        except RuntimeError as exc:
            return {"raised": str(exc)}

    def test_no_new_buy_into_the_users_own_shares(self):
        engine, store = self._order_engine(LIVE_ADOPTED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
            result = self._run(engine, store)
        engine._submit_order.assert_not_called()
        self.assertTrue(result.get("evidence_blocked"))
        self.assertIn("엔진이 사지 않은 보유 13주", result["message"])

    def test_a_symbol_without_own_shares_reaches_the_order_path(self):
        # The balance holds 000660 only: nothing of 005930 to protect.
        engine, store = self._order_engine({"005930.KS": {"symbol": "005930", "market": "KS", "strategy_id": "vrev",
                                                          "position_qty": 0, "orders": []}}, LIVE_BALANCE[:1])
        with _live():
            result = self._run(engine, store)
        self.assertFalse(result.get("evidence_blocked", False))
        engine._submit_order.assert_called_once()

    def test_own_shares_are_neither_seed_nor_slot_nor_add_on_candidate(self):
        engine, _ = _live_engine({}, [], UNLOCKED)
        engine.active_positions = lambda **kwargs: [
            {"symbol": "233740", "market": "KS", "position_qty": 10, "avg_price": 10000, "current_price": 10000,
             "auto_managed": True, "broker_unmanaged_position": False},
            {"symbol": "005930", "market": "KS", "position_qty": 13, "avg_price": 276576.92, "current_price": 189900,
             "auto_managed": False, "broker_unmanaged_position": True, "broker_unmanaged_qty": 13}]
        with _live():
            budget = engine.portfolio_usage(use_live_price=False, budget_only=True)
            full = engine.portfolio_usage(use_live_price=False)
        self.assertEqual(budget["position_count"], 1)
        self.assertEqual(budget["active_entry_seed_krw"], 100000)
        self.assertEqual([row["symbol"] for row in budget["active_positions"]], ["233740"])
        self.assertEqual(full["position_count"], 2)  # account exposure keeps every holding


class LockNoticeTests(unittest.TestCase):
    def test_live_adopted_rows_are_reported_as_not_auto_traded(self):
        engine, _ = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
            notice = engine.lock_release_notice("005930")
        self.assertFalse(notice["requires_ack"])
        self.assertFalse(notice["blocked"])
        self.assertEqual(len(notice["notices"]), 1)
        self.assertIn("기존 보유 13주", notice["notices"][0])
        self.assertIn("자동매매 대상이 아닙니다", notice["notices"][0])

    def test_paper_unlock_would_adopt_and_asks_for_confirmation(self):
        engine, _ = _live_engine({}, PaperAdoptionTests.BALANCE, {"symbols": {"005930": True}})
        with _paper():
            engine._sync_broker_positions(market_filter="KS")
            notice = engine.lock_release_notice("005930")
        self.assertTrue(notice["requires_ack"])
        self.assertEqual(notice["ack"], "holdings-v1:005930:13")
        self.assertIn("13주", notice["notices"][0])

    def test_a_ledger_above_the_engines_own_fills_is_shown(self):
        # Mixed: the engine bought 10, the balance (and so the ledger) is 15.
        engine, _ = _live_engine({"233740.KS": _bought("233740", 15, 10000.0)}, [], UNLOCKED)
        state = engine._load_state_map()
        state["233740.KS"]["orders"][0].update(qty=10, filled_qty=10)
        engine._load_state_map = lambda: copy.deepcopy(state)
        with _live():
            notice = engine.lock_release_notice("233740")
        self.assertTrue(notice["requires_ack"])
        self.assertEqual(notice["exposed_qty"], 5)
        self.assertIn("나머지 5주", notice["notices"][0])

    def test_a_position_the_engine_bought_needs_no_notice(self):
        engine, _ = _live_engine({"233740.KS": _bought("233740", 10, 10000.0)}, [], UNLOCKED)
        with _live():
            notice = engine.lock_release_notice("233740")
        self.assertEqual(notice["notices"], [])
        self.assertFalse(notice["requires_ack"])

    def test_us_symbols_are_left_to_their_own_lane(self):
        engine, _ = _live_engine({}, [], UNLOCKED)
        engine._load_state_map = Mock(side_effect=AssertionError("US symbol read the KS ledger"))
        self.assertEqual(engine.lock_release_notice("TQQQ")["notices"], [])


class _DB:
    def __init__(self):
        self.rows = {}

    def get(self, key):
        return self.rows.get(key)

    def insert(self, row):
        self.rows[row["key"]] = dict(row, id=row["key"])

    def update(self, values, id):
        self.rows[id].update(values)


class UnlockConfirmationTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"TRADING_MODE": "LIVE"})
        env.start()
        self.addCleanup(env.stop)
        self.db = _DB()
        self.notice = {"symbol": "005930", "notices": ["장부 수량 15주 중 엔진 주문 근거는 10주입니다."],
                       "requires_ack": True, "ack": "holdings-v1:005930:5"}
        self.engine = SimpleNamespace(lock_release_notice=Mock(side_effect=lambda symbol: copy.deepcopy(self.notice)))
        self.struct = SimpleNamespace(db=lambda name: self.db, broker_provider="kis",
                                      broker_api=SimpleNamespace(account_no="12345678-01"),
                                      _current_user_id=lambda: "owner-a", _current_user_is_admin=lambda uid: True,
                                      daytrade_engine=self.engine)
        self.policy = order_policy.Policy(self.struct)

    def unlock(self, **kwargs):
        return self.policy.update(symbol="005930", locked=False, confirmation=order_policy.WARNING_VERSION, **kwargs)

    def locked(self):
        return self.policy.read()["symbols"].get("005930", True) is not False

    def test_unlock_needs_the_holdings_confirmation(self):
        with self.assertRaisesRegex(ValueError, "엔진 주문 근거는 10주"):
            self.unlock()
        with self.assertRaises(ValueError):
            self.unlock(holding_ack="holdings-v1:005930:4")  # a stale quantity
        self.assertTrue(self.locked())
        self.unlock(holding_ack="holdings-v1:005930:5")
        self.assertFalse(self.locked())

    def test_an_informational_notice_needs_no_extra_confirmation(self):
        self.notice.update(requires_ack=False, ack="", notices=["기존 보유 13주는 자동매매 대상이 아닙니다."])
        self.unlock()
        self.assertFalse(self.locked())

    def test_an_unreadable_ledger_keeps_the_lock(self):
        for error in (OSError("state file busy"), json.JSONDecodeError("broken", "{", 0)):
            self.engine.lock_release_notice = Mock(side_effect=error)
            with self.assertRaisesRegex(ValueError, "확인하지 못해"):
                self.unlock()
            self.assertTrue(self.locked())

    def test_locking_and_us_symbols_do_not_read_the_ledger(self):
        self.policy.update(symbol="005930", locked=True)
        self.policy.update(symbol="TQQQ", locked=False, confirmation=order_policy.WARNING_VERSION)
        self.engine.lock_release_notice.assert_not_called()

    def test_a_blocked_notice_keeps_the_lock_even_with_the_ack(self):
        # 12-05 review C1(b).
        self.notice.update(blocked=True, blocked_reason="단타 장부에 엔진 주문 근거 없이 관리 수량 3주가 아직 남아 있습니다. "
                                                        "다음 잔고 동기화에서 개인 보유로 분류된 뒤에 잠금을 해제할 수 있습니다.")
        with self.assertRaisesRegex(ValueError, "다음 잔고 동기화"):
            self.unlock(holding_ack="holdings-v1:005930:5")
        self.assertTrue(self.locked())

    def test_the_live_leftovers_keep_their_lock_until_the_next_sync(self):
        # 12-05 review C1(b), end to end: the real engine on the two LIVE rows.
        engine, _ = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        self.struct.daytrade_engine = engine
        with _live():
            with self.assertRaisesRegex(ValueError, "다음 잔고 동기화"):
                self.unlock()
            self.assertTrue(self.locked())
            engine._sync_broker_positions(market_filter="KS")
            self.unlock()  # shown as the user's own now: an informational notice
        self.assertFalse(self.locked())


# ---------------------------------------------------------------------------
# 12-05 order-safety review ("조건부"): each reviewer probe as a test. On the
# first-round code these fail; see the report for the baseline run.
# ---------------------------------------------------------------------------

def _order_stubs(engine, submit_side_effect=None):
    """The order path up to the broker call; the broker itself is a Mock."""
    engine._order_blocked_reason = lambda *args, **kwargs: ""
    engine.broker = Mock()
    engine._broker = lambda: engine.broker
    engine._submit_order = Mock(side_effect=submit_side_effect or RuntimeError("order path reached"))
    engine._log_order_failure = lambda *args, **kwargs: None
    engine.signal_status = lambda *args, **kwargs: {"signal": {}, "runtime": {}, "state": {}}
    return engine


def _order_status(symbol, state, action, qty, price, reason):
    return {"symbol": symbol, "market": "KS", "name": symbol, "state": copy.deepcopy(state), "profile": {},
            "runtime": {"risk_status": "SAFE", "issues": [], "warnings": []},
            "signal": {"action": action, "order_qty": qty, "current_price": price, "reason": reason,
                       "price_source": "kis_quote"}}


def _run_order(engine, symbol, status, force=False, allow_buy=True, forced_sell_qty=None):
    try:
        with patch.object(_StrategyStub, "daytrade_entry_issue", lambda self, symbol: "", create=True):
            return engine._execute_live_locked(symbol, "KS", 1000000, symbol, "vrev", force, allow_buy, False,
                                               forced_sell_qty, "총 주식 노출 초과 자동 축소 (테스트)", 0, status)
    except RuntimeError as exc:
        return {"raised": str(exc)}


def _sent_error(message="KIS API request failed: Read timed out"):
    """What KisApi._request raises once the POST went out (order_sent)."""
    error = RuntimeError(message)
    error.order_sent = True
    return error


class ReviewC1StaleAdoptedRowTests(unittest.TestCase):
    """Unlocked LIVE adoption leftovers before any successful balance read
    (FirstSyncFailsProbe): the ledger alone keeps them out of every order."""

    @staticmethod
    def _failed_read(use_cache_only=False):
        return {"holdings": [], "holdings_ok": False}

    def _watch(self, state_map, close_window=False):
        engine, store = _exit_watch_engine(state_map, LIVE_BALANCE, UNLOCKED, close_window=close_window)
        engine._fetch_kis_balance_raw = self._failed_read
        engine.execute_live = Mock(return_value={"executed": False, "submitted": True, "message": "sent",
                                                 "status": {"signal": {"action": "SELL_STOP_LOSS"}}})
        with _live():
            result = engine.kr_execute_exit_watch(requested_seed=5000000)
        return engine, store, result

    def test_a_failed_first_balance_read_does_not_stop_them_out(self):
        for close_window in (False, True):
            engine, store, result = self._watch(LIVE_ADOPTED, close_window)
            engine.execute_live.assert_not_called()
            self.assertEqual(result["watched_count"], 0, close_window)
            self.assertEqual(result["gross_exposure"], 0, close_window)
            self.assertEqual(store(), LIVE_ADOPTED)  # nothing decided without a balance answer
            self.assertTrue(any("자동청산 감시에서 제외" in message for _level, message in engine.logs))

    def test_an_engine_position_is_still_stopped_out_on_a_failed_read(self):
        engine, _, result = self._watch({"233740.KS": _bought("233740", 10, 10000.0, last_price=9000.0)})
        self.assertEqual(result["watched_count"], 1)
        engine.execute_live.assert_called_once()
        signal = engine.execute_live.call_args.kwargs["precomputed_status"]["signal"]
        self.assertEqual((signal["action"], signal["order_qty"]), ("SELL_STOP_LOSS", 10))

    def test_the_order_path_refuses_them_too(self):
        # kr_auto_cycle signals and the forced deleverage reach execute_live directly.
        cases = (
            ("000660", "SELL_STOP_LOSS", 3, 1259000.0, "자동 손절가 확인 (평단가 -1.5%)", {}),
            ("005930", "BUY2", 5, 189900.0, "V-REV 2차 눌림 추가 매수 조건 충족", {}),
            ("005930", "HOLD", 0, 189900.0, "과다 노출 축소 검사 실행", {"force": True, "allow_buy": False, "forced_sell_qty": 13}),
        )
        for symbol, action, qty, price, reason, kwargs in cases:
            engine, _ = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, UNLOCKED)
            _order_stubs(engine)
            status = _order_status(symbol, LIVE_ADOPTED[f"{symbol}.KS"], action, qty, price, reason)
            with _live():
                result = _run_order(engine, symbol, status, **kwargs)
            engine._submit_order.assert_not_called()
            self.assertTrue(result.get("evidence_blocked"), (action, result))
            self.assertIn("엔진 주문 근거가 없는 장부 수량", result["message"])

    def test_unlocking_waits_for_the_next_sync(self):
        engine, _ = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, LOCKED)
        with _live():
            notice = engine.lock_release_notice("000660")
            self.assertTrue(notice["blocked"])
            self.assertIn("관리 수량 3주", notice["blocked_reason"])
            self.assertIn("다음 잔고 동기화", notice["blocked_reason"])
            engine._sync_broker_positions(market_filter="KS")
            self.assertFalse(engine.lock_release_notice("000660")["blocked"])


class ReviewC2UnknownBuyTests(unittest.TestCase):
    """A buy whose answer was lost (UnknownResponseBuyProbe)."""
    STATE = {"233740.KS": {"symbol": "233740", "market": "KS", "strategy_id": "vrev", "position_qty": 0, "orders": []}}
    FILLED = [{"symbol": "233740", "qty": 10, "avg_price": 10000.0, "current_price": 10000.0}]

    def _buy(self, error=None, order=None, fill_error=None, engine=None, store=None):
        if engine is None:
            engine, store = _live_engine(self.STATE, [], UNLOCKED)
            _order_stubs(engine, submit_side_effect=error)
            if order is not None:
                engine._submit_order = Mock(return_value=order)
                engine._resolve_domestic_fill = Mock(side_effect=fill_error)
        status = _order_status("233740", store()["233740.KS"], "BUY1", 10, 10000.0, "V-REV 1차 눌림 매수 조건 충족")
        with _live():
            result = _run_order(engine, "233740", status)
        return engine, store, result

    def test_a_buy_whose_answer_was_lost_leaves_engine_evidence(self):
        engine, store, _ = self._buy(error=_sent_error())
        row = store()["233740.KS"]
        self.assertEqual([(r["action"], r["qty"], r["status"]) for r in row["orders"]], [("BUY1", 10, "SENT_UNKNOWN")])
        self.assertEqual(engine._state_order_open_position(row)["qty"], 0)  # never a holding by itself
        self.assertEqual(engine._engine_backed_qty(row), 10)
        self.assertTrue(any("응답 불명" in message for _level, message in engine.logs))
        # It did reach KIS and filled: the balance lists 10 shares.
        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": copy.deepcopy(self.FILLED)}
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        row = store()["233740.KS"]
        self.assertEqual(row["position_qty"], 10)
        self.assertFalse(row["broker_unmanaged_position"])
        engine._submit_order.assert_called_once()  # never re-sent

    def test_an_accepted_buy_whose_bookkeeping_failed_keeps_its_row(self):
        _engine, store, _ = self._buy(order={"order_no": "0000077777", "exchange": "KRX"},
                                      fill_error=RuntimeError("fills query crashed"))
        rows = store()["233740.KS"]["orders"]
        self.assertEqual([(r["status"], r["order_no"]) for r in rows], [("SENT_UNKNOWN", "0000077777")])

    def test_nothing_is_left_for_a_buy_that_never_went_out_or_was_rejected(self):
        not_sent = _sent_error("PAPER safety guard blocked")
        not_sent.order_sent = False
        for error in (RuntimeError("실투자 주문 권한을 확인할 수 없습니다."),  # before the POST
                      not_sent,
                      RuntimeError("국내주식 BUY 주문 실패 [233740]: 매매불가 종목 (qty=10)")):  # KIS answered
            _engine, store, _ = self._buy(error=error)
            self.assertEqual(store()["233740.KS"]["orders"], [], str(error))

    def test_no_second_buy_while_the_unknown_buy_is_open(self):
        engine, store, _ = self._buy(error=_sent_error())
        engine._order_failure_cooldown_issue = lambda *args, **kwargs: ""  # past the failure cooldown
        _engine, _store, result = self._buy(engine=engine, store=store)
        self.assertTrue(result.get("evidence_blocked"))
        self.assertIn("응답 불명", result["message"])
        engine._submit_order.assert_called_once()

    def test_an_unknown_buy_the_balance_never_shows_stops_counting(self):
        engine, store, _ = self._buy(error=_sent_error())  # its row: 10:00:00
        engine._timestamp = lambda: "2026-05-26 10:01:00"
        with _live():
            engine._sync_broker_positions(market_filter="KS")  # left out: absence starts
            self.assertEqual(store()["233740.KS"]["broker_absent_since"], "2026-05-26 10:01:00")
            engine._now = lambda: datetime.datetime(2026, 5, 26, 10, 40)
            engine._timestamp = lambda: "2026-05-26 10:40:00"
            engine._sync_broker_positions(market_filter="KS")  # 39 minutes left out: lot closed
            row = store()["233740.KS"]
            self.assertEqual(row["position_flat_at"], "2026-05-26 10:01:00")
            self.assertEqual(engine._engine_backed_qty(row), 0)
            # Shares the user buys later are not taken for it.
            engine._fetch_kis_balance_raw = lambda use_cache_only=False: {
                "holdings": [{"symbol": "233740", "qty": 7, "avg_price": 9500.0}]}
            engine._sync_broker_positions(market_filter="KS")
        row = store()["233740.KS"]
        self.assertEqual(row["position_qty"], 0)
        self.assertEqual(row["broker_unmanaged_qty"], 7)


class KisOrderSentFlagTests(unittest.TestCase):
    """kis_api tells the caller whether a failed order went out (C2)."""

    def setUp(self):
        import tempfile
        import test_trade_verifier as tvt
        self.tvt = tvt
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.verifier = tvt.tv.Verifier(os.path.join(tmp.name, "acct.json"), broker=tvt.Broker())

    def _api(self, with_verifier=True):
        struct = self.tvt._StructStub()
        if with_verifier:
            struct.trade_verifier = self.verifier
        api = self.tvt.kis_api.KisApi(struct)
        api._rate_limit_wait = Mock()
        api._session = Mock()
        api._assert_safe_request = Mock()
        api.get_token = Mock(return_value="token")
        return api

    def _timeout(self, api):
        api._session.post.side_effect = self.tvt.kis_api.requests.exceptions.ReadTimeout("timeout")
        with self.assertRaises(Exception) as ctx:
            api._request("POST", self.tvt.KS_PATH, "TTTC0012U", body=self.tvt.ks_body())
        return ctx.exception

    def test_a_transport_error_after_the_post_says_sent(self):
        for with_verifier in (True, False):
            self.assertIs(getattr(self._timeout(self._api(with_verifier)), "order_sent", None), True, with_verifier)
        self.assertEqual(self.verifier.ledger.load()["records"][-1]["outcome"], "UNKNOWN")  # as before

    def test_a_refusal_before_the_post_says_not_sent(self):
        api = self._api()
        self._timeout(api)  # leaves this thread's flag set
        api._assert_safe_request = Mock(side_effect=RuntimeError("OFF"))
        with self.assertRaises(RuntimeError) as ctx:
            api._request("POST", self.tvt.KS_PATH, "TTTC0012U", body=self.tvt.ks_body())
        self.assertIs(getattr(ctx.exception, "order_sent", False), False)
        api._session.post.assert_called_once()


class ReviewC3SessionResetTests(unittest.TestCase):
    """The mark survives the KS session reset (SessionResetProbe), and the
    balance at order time refuses a buy the ledger does not mark."""
    EMPTY = {"005930.KS": {"symbol": "005930", "market": "KS", "strategy_id": "vrev", "position_qty": 0, "orders": []}}
    BUY = ("BUY1", 5, 189900.0, "V-REV 1차 눌림 매수 조건 충족")

    def test_the_mark_survives_the_session_reset_and_the_buy_is_refused(self):
        from test_daytrade_p0_exit_fixes import LIVE_PROFILE
        engine, store = _live_engine(LIVE_ADOPTED, LIVE_BALANCE, UNLOCKED)
        engine._profile_for = lambda *args, **kwargs: dict(LIVE_PROFILE)
        engine._aggregate_ticks_to_candle = lambda *args: None
        engine._market_buy_budget = lambda *args, **kwargs: {"budget_total": 1000000, "buy_budget": 1000000}
        engine._guardrails = lambda *args, **kwargs: {"issues": [], "warnings": []}
        engine._latest_snapshot = lambda *args, **kwargs: (
            {"date": "2026-12-07", "prev_close": 190000, "prev_close_confirmed": True},
            {"close": 189900, "open": 190000, "vwap": 190000, "indicator_bar_count": 30, "price_source": "kis_quote"})
        engine._load_runtime_logs = lambda *args, **kwargs: []
        with _live(), patch.object(_StrategyStub, "_event_filter_snapshot", create=True, return_value={"blocked": False}):
            engine._sync_broker_positions(market_filter="KS")
            status = engine.signal_status("005930", market="KS", seed=1000000, strategy_id="vrev", sync_broker=True)
        stored = store()["005930.KS"]
        self.assertEqual(stored["session_date"], "2026-12-07")  # the reset ran
        self.assertTrue(stored["broker_unmanaged_position"])
        self.assertEqual(stored["broker_unmanaged_qty"], 13)
        self.assertTrue(status["state"]["broker_unmanaged_position"])
        _order_stubs(engine)
        with _live():
            result = _run_order(engine, "005930", _order_status("005930", status["state"], *self.BUY))
        engine._submit_order.assert_not_called()
        self.assertTrue(result.get("evidence_blocked"))

    def test_the_balance_at_order_time_refuses_a_buy_the_ledger_does_not_mark(self):
        engine, _ = _live_engine(self.EMPTY, LIVE_BALANCE, UNLOCKED)
        _order_stubs(engine)
        with _live():
            result = _run_order(engine, "005930", _order_status("005930", self.EMPTY["005930.KS"], *self.BUY))
        engine._submit_order.assert_not_called()
        self.assertIn("엔진 주문 근거가 없는 보유 13주가 잔고에 있는", result["message"])

    def test_an_unreadable_balance_refuses_the_buy_but_not_the_exit(self):
        ledger = dict(self.EMPTY, **{"233740.KS": _bought("233740", 10, 10000.0)})
        engine, _ = _live_engine(ledger, [], UNLOCKED)
        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {"holdings": [], "holdings_ok": False}
        _order_stubs(engine)
        with _live():
            result = _run_order(engine, "005930", _order_status("005930", ledger["005930.KS"], *self.BUY))
            engine._submit_order.assert_not_called()
            self.assertIn("잔고를 읽지 못해", result["message"])
            _run_order(engine, "233740", _order_status("233740", ledger["233740.KS"], "SELL_STOP_LOSS", 10, 9000.0,
                                                       "자동 손절가 확인 (평단가 -1.5%)"))
        engine._submit_order.assert_called_once()  # the stop-loss still goes out


class ReviewR1MarkAndManualSellTests(unittest.TestCase):
    """ManualSellPartialProbe and LostLedgerProbe."""

    def test_the_remainder_of_a_partial_manual_sell_stays_managed(self):
        manual = [{"timestamp": "2026-12-04 10:00:00", "action": "SELL_MANUAL_NOW", "qty": 10, "price": 9000.0,
                   "status": "", "filled_qty": 0, "order_no": "0000033333"}]
        row = _bought("233740", 10, 10000.0, manual)
        row.update(position_qty=0, avg_price=0.0, flat_after_exit_at=time.time() - 400)
        engine, store = _live_engine({"233740.KS": row},
                                     [{"symbol": "233740", "qty": 6, "avg_price": 10000.0, "current_price": 9000.0}],
                                     UNLOCKED)
        self.assertEqual(engine._state_order_open_position(row)["qty"], 0)  # the rebuild counts it as sold
        self.assertEqual(engine._engine_backed_qty(row), 10)  # the evidence does not
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        stored = store()["233740.KS"]
        self.assertEqual(stored["position_qty"], 6)
        self.assertFalse(stored["broker_unmanaged_position"])

    def test_every_new_mark_is_logged_and_the_owner_alerted_once(self):
        engine, store = _live_engine({}, [{"symbol": "233740", "qty": 10, "avg_price": 10000.0}], UNLOCKED)
        engine._notify_owner = Mock(return_value=True)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["broker_unmanaged_qty"], 10)
        self.assertTrue(any(level == "warning" and "233740 엔진 주문 근거가 없는 잔고 10주를 개인 보유로 표시" in message
                            for level, message in engine.logs))
        engine._notify_owner.assert_called_once()
        self.assertEqual(engine._notify_owner.call_args.kwargs.get("market"), "KS")
        engine.logs.clear()
        with _live():
            engine._sync_broker_positions(market_filter="KS")  # the same mark: nothing new
        self.assertEqual(engine.logs, [])
        engine._fetch_kis_balance_raw = lambda use_cache_only=False: {
            "holdings": [{"symbol": "233740", "qty": 12, "avg_price": 10000.0}]}
        with _live():
            engine._sync_broker_positions(market_filter="KS")  # logged again, alerted once per mark
        self.assertTrue(any("잔고 12주" in message for _level, message in engine.logs))
        engine._notify_owner.assert_called_once()

    def test_a_mark_right_after_an_engine_sell_points_at_the_fill(self):
        sold = copy.deepcopy(ExistingSafeguardTests.SOLD)
        state = {"233740.KS": {"symbol": "233740", "market": "KS", "strategy_id": "vrev", "position_qty": 0,
                               "avg_price": 0.0, "orders": sold, "position_flat_at": "2026-12-04 10:20:00",
                               "flat_after_exit_at": time.time() - daytrade_engine._READOPT_GRACE_SEC - 20}}
        engine, _ = _live_engine(state, ExistingSafeguardTests.LAGGING, UNLOCKED)
        engine._notify_owner = Mock(return_value=True)
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertTrue(any("잔고 717주를 개인 보유로 표시" in message and "직전 엔진 매도" in message
                            for _level, message in engine.logs))


class ReviewR2StaleUnconfirmedSellTests(unittest.TestCase):
    """StaleUnconfirmedSellProbe: the engine sold its 10 (sell never
    confirmed: the KS reset cleared pending_sell_*, LIVE runs no
    reconciliation). The shares left the balance; later the user buys 7."""

    def test_the_lot_closes_and_backs_no_later_buy(self):
        unconfirmed = [{"timestamp": "2026-05-25 15:19:00", "action": "SELL_FULL", "qty": 10, "price": 9000.0,
                        "status": "ACCEPTED_UNVERIFIED", "filled_qty": 0, "order_no": "0000022222"}]
        row = _bought("233740", 10, 10000.0, unconfirmed)
        row["orders"][0]["timestamp"] = "2026-05-25 09:40:00"
        row.update(position_qty=0, avg_price=0.0)
        engine, store = _live_engine({"233740.KS": row}, [], UNLOCKED)
        with _live():
            engine._sync_broker_positions(market_filter="KS")  # left out: absence starts
            self.assertEqual(store()["233740.KS"]["broker_absent_since"], "2026-05-26 10:00:00")
            ledger = store()
            ledger["233740.KS"]["broker_absent_since"] = "2026-05-26 09:00:00"  # an hour of reads without it
            engine._save_state_map(ledger)
            engine._sync_broker_positions(market_filter="KS")
            self.assertEqual(store()["233740.KS"]["position_flat_at"], "2026-05-26 09:00:00")
            engine._fetch_kis_balance_raw = lambda use_cache_only=False: {
                "holdings": [{"symbol": "233740", "qty": 7, "avg_price": 9500.0, "current_price": 9500.0}]}
            engine._sync_broker_positions(market_filter="KS")
        stored = store()["233740.KS"]
        self.assertEqual(stored["position_qty"], 0)
        self.assertEqual(stored["broker_unmanaged_qty"], 7)


_MISSING = object()


class _LedgerFs:
    """season 2.5.2's fs.read.json (season/util/filesystem.py): a file it
    cannot open or read raises, or returns `default` when one is given;
    text that is not JSON (a file cut mid-write, an empty file) returns
    None without raising (filesystem.__json__). fail_from: the read count
    from which reads fail; failure: "parse" (None) or "open" (raises)."""

    def __init__(self, payload, fail_from=None, present=True, failure="parse"):
        self.payload, self.fail_from, self.present, self.reads = payload, fail_from, present, 0
        self.failure = failure
        self.read = SimpleNamespace(json=self._json)

    def exists(self, path):
        return self.present

    def _json(self, path, default=_MISSING):
        self.reads += 1
        if self.fail_from is not None and self.reads >= self.fail_from:
            if self.failure == "parse":
                return None  # season swallows the JSON error, default or not
            if default is _MISSING:
                raise PermissionError(13, "Permission denied")
            return default
        return copy.deepcopy(self.payload)


def _real_ledger_engine(store_map, holdings, fs):
    engine, store = _live_engine(store_map, holdings, UNLOCKED)
    del engine._load_state_map  # the engine's own reader, on a fake file system
    engine._fs = lambda: fs
    engine._daytrade_state_visible = lambda: True
    return engine, store


class ReviewR3LedgerReadTests(unittest.TestCase):
    """An unreadable ledger is not an empty one (LostLedgerProbe, R3)."""
    BALANCE = LIVE_BALANCE + [{"symbol": "233740", "qty": 10, "avg_price": 10000.0}]

    def test_the_sync_skips_an_unreadable_ledger(self):
        engine, store = _real_ledger_engine(LIVE_ADOPTED, self.BALANCE, _LedgerFs(LIVE_ADOPTED, fail_from=1))
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store(), LIVE_ADOPTED)  # nothing replaced, nothing marked
        self.assertTrue(any("단타 장부를 읽지 못해" in message for _level, message in engine.logs))

    def test_a_ledger_unreadable_at_the_save_is_not_overwritten(self):
        ledger = {"233740.KS": _bought("233740", 10, 10000.0)}
        engine, store = _real_ledger_engine(ledger, self.BALANCE, _LedgerFs(ledger, fail_from=2))
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store(), ledger)

    def test_the_unlock_notice_refuses_an_unreadable_ledger(self):
        engine, _ = _real_ledger_engine({}, [], _LedgerFs(LIVE_ADOPTED, fail_from=1))
        with _live():
            with self.assertRaises(RuntimeError):
                engine.lock_release_notice("005930")

    def test_a_ledger_that_cannot_be_opened_is_unread_too(self):
        engine, store = _real_ledger_engine(LIVE_ADOPTED, self.BALANCE,
                                            _LedgerFs(LIVE_ADOPTED, fail_from=1, failure="open"))
        with _live():
            self.assertTrue(getattr(engine._load_state_map(), "unread", False))
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store(), LIVE_ADOPTED)

    def test_a_paper_non_admin_request_reads_no_ledger_as_before(self):
        # Day trading is admin-only; such a request has no ledger of its own.
        engine, _ = _real_ledger_engine({}, [], _LedgerFs(LIVE_ADOPTED))
        engine._daytrade_state_visible = lambda: False
        state_map = engine._load_state_map()
        self.assertEqual(state_map, {})
        self.assertFalse(getattr(state_map, "unread", False))

    def test_a_missing_ledger_file_is_an_empty_ledger(self):
        engine, store = _real_ledger_engine({}, [{"symbol": "233740", "qty": 10, "avg_price": 10000.0}],
                                            _LedgerFs(None, present=False))
        with _live():
            self.assertFalse(getattr(engine._load_state_map(), "unread", False))
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["broker_unmanaged_qty"], 10)


def _season_fs(root):
    """season's own filesystem (the one wiz.project.fs() returns) on a
    temporary folder. Its in-place write.json is wrapped in a Mock to see
    the fallback; it still writes."""
    from season.util.filesystem import filesystem
    fs = filesystem(root)
    fs.write.json = Mock(side_effect=fs.write.json)
    return fs


class _SeasonLedgerCase(unittest.TestCase):
    """The engine's own reader and writer, on season's filesystem in a
    temporary folder. Nothing under data/ is read or written."""
    holdings = []

    def setUp(self):
        import shutil
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="ks-ledger-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fs = _season_fs(self.tmp)
        engine, _ = _live_engine({}, self.holdings, UNLOCKED)
        del engine._load_state_map
        del engine._save_state_map
        engine._fs = lambda: self.fs
        engine._daytrade_state_visible = lambda: True
        engine._notify_owner = Mock(return_value=True)
        self.engine = engine
        patcher = _live()
        patcher.start()
        self.addCleanup(patcher.stop)
        daytrade_engine._UNREAD_LEDGER_ALERTS.clear()
        self.addCleanup(daytrade_engine._UNREAD_LEDGER_ALERTS.clear)
        self.path = self.fs.abspath(engine._state_path())
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    def _write_ledger(self, text):
        with open(self.path, "w") as handle:
            handle.write(text)

    def _raw(self):
        with open(self.path) as handle:
            return handle.read()

    def _ledger(self):
        return json.loads(self._raw())

    def _files(self, part):
        return sorted(name for name in os.listdir(os.path.dirname(self.path)) if part in name)


class ReviewSeasonBadLedgerTests(_SeasonLedgerCase):
    """3rd re-review: season's fs.read.json returns None, without raising,
    for a ledger cut mid-write or left empty (0 bytes); _load_state_map
    took that None for an empty ledger (unread=False). Then _store_state
    saved one row over it with no copy or alert, and the sync marked the
    engine's 233740 x10 as the user's own and saved that."""
    holdings = [{"symbol": "233740", "qty": 10, "avg_price": 10000.0, "current_price": 10000.0}]
    CASES = {
        "truncated": '{\n    "233740.KS": {\n        "symbol": "233740",\n        "orders": [\n',
        "empty": "",
        "null": "null",
    }

    def _fresh(self, text):
        """A new temporary folder and engine, the ledger file holding `text`."""
        self.setUp()
        self._write_ledger(text)

    def test_season_itself_returns_none_for_these_files(self):
        for label, text in self.CASES.items():
            with self.subTest(ledger=label):
                self._fresh(text)
                self.assertIsNone(self.fs.read.json(self.engine._state_path()))
                self.assertTrue(getattr(self.engine._load_state_map(), "unread", False))

    def test_store_state_keeps_a_copy_and_alerts_once(self):
        for label, text in self.CASES.items():
            with self.subTest(ledger=label):
                self._fresh(text)
                self.engine._store_state({"symbol": "005930", "market": "KS", "position_qty": 0, "orders": []})
                kept = self._files(".unread-")
                self.assertEqual(len(kept), 1)
                with open(os.path.join(os.path.dirname(self.path), kept[0])) as handle:
                    self.assertEqual(handle.read(), text)
                self.assertEqual(list(self._ledger()), ["005930.KS"])
                self.engine._notify_owner.assert_called_once()
                self.assertEqual(len([1 for level, _m in self.engine.logs if level == "error"]), 1)

    def test_the_sync_skips_marks_nothing_saves_nothing_and_alerts_once(self):
        for label, text in self.CASES.items():
            with self.subTest(ledger=label):
                self._fresh(text)
                for _ in range(3):
                    self.engine._sync_broker_positions(market_filter="KS")
                self.assertEqual(self._raw(), text)  # untouched: no mark, no save
                self.assertEqual(self._files(".unread-"), [])
                self.assertTrue(any("단타 장부를 읽지 못해" in message for _level, message in self.engine.logs))
                self.engine._notify_owner.assert_called_once()  # once per spell, not per sync
                self.assertEqual(self.engine._notify_owner.call_args.kwargs.get("market"), "KS")
                self.assertIn("청산 감시", self.engine._notify_owner.call_args.args[0])
                # Repaired, then broken again: a new spell alerts again.
                self._write_ledger(json.dumps({"233740.KS": _bought("233740", 10, 10000.0)}, indent=4))
                self.engine._sync_broker_positions(market_filter="KS")
                self.assertEqual(self._ledger()["233740.KS"]["position_qty"], 10)
                self.assertFalse(self._ledger()["233740.KS"].get("broker_unmanaged_position"))
                self._write_ledger(text)
                self.engine._sync_broker_positions(market_filter="KS")
                self.assertEqual(self.engine._notify_owner.call_count, 2)

    def test_unlocking_is_refused(self):
        for label, text in self.CASES.items():
            with self.subTest(ledger=label):
                self._fresh(text)
                with self.assertRaises(RuntimeError):
                    self.engine.lock_release_notice("233740")


class ReviewLedgerSaveTests(_SeasonLedgerCase):
    """12-06 re-review: a save over an unreadable ledger (season's
    fs.write.json empties the file first, so a crash mid-write breaks it;
    the next _store_state then saved one row over it: ('_UnreadState',
    ['005930.KS'])), the atomic save and its fallbacks."""
    CORRUPT = '{\n    "000660.KS": {\n        "symbol": "000660",\n        "orders": [\n'  # cut mid-write

    def _leftovers(self):
        return sorted(name for name in os.listdir(os.path.dirname(self.path)) if name.endswith(".tmp"))

    def test_a_save_over_an_unreadable_ledger_keeps_a_copy_logs_and_alerts_once(self):
        self._write_ledger(self.CORRUPT)
        self.engine._store_state({"symbol": "005930", "market": "KS", "position_qty": 0, "orders": []})
        kept = f"{self.path}.unread-{self.engine._now().strftime('%Y%m%d-%H%M%S')}"
        with open(kept) as handle:
            self.assertEqual(handle.read(), self.CORRUPT)  # the unreadable file, byte for byte
        self.assertEqual(list(self._ledger()), ["005930.KS"])  # still saved (a pending row must not be lost)
        errors = [message for level, message in self.engine.logs if level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("읽지 못한 채 저장", errors[0])
        self.assertIn(os.path.basename(kept), errors[0])
        self.assertIn("005930.KS", errors[0])
        self.engine._notify_owner.assert_called_once()
        self.assertEqual(self.engine._notify_owner.call_args.kwargs.get("market"), "KS")
        # The file reads again: the next save is an ordinary one.
        self.engine._store_state({"symbol": "233740", "market": "KS", "position_qty": 0, "orders": []})
        self.assertEqual(sorted(self._ledger()), ["005930.KS", "233740.KS"])
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.path)) if ".unread-" in n],
                         [os.path.basename(kept)])
        self.engine._notify_owner.assert_called_once()
        self.assertEqual(len([1 for level, _m in self.engine.logs if level == "error"]), 1)

    def test_a_second_event_in_the_same_second_keeps_its_own_copy(self):
        for text in (self.CORRUPT, self.CORRUPT + "x"):
            self._write_ledger(text)
            self.engine._store_state({"symbol": "005930", "market": "KS", "position_qty": 0, "orders": []})
        names = sorted(n for n in os.listdir(os.path.dirname(self.path)) if ".unread-" in n)
        self.assertEqual(len(names), 2)
        self.assertEqual(self.engine._notify_owner.call_count, 2)

    def test_the_mark_reaches_the_save_on_paths_that_used_or_empty(self):
        # _store_signal_state used `_load_state_map() or {}`: an empty unread
        # map is falsy, so the plain {} it got instead saved without a copy.
        self._write_ledger(self.CORRUPT)
        self.engine._store_signal_state({"symbol": "AAPL", "market": "US", "position_qty": 0, "orders": []}, marks={})
        self.assertTrue(any(".unread-" in n for n in os.listdir(os.path.dirname(self.path))))
        self.engine._notify_owner.assert_called_once()

    def test_the_save_writes_a_temporary_file_and_replaces_the_ledger(self):
        self._write_ledger(json.dumps({"000660.KS": {"symbol": "000660"}}, indent=4))
        real_replace, real_fsync = os.replace, os.fsync
        replaced, synced = [], []

        def replace(src, dst):
            replaced.append((src, dst))
            return real_replace(src, dst)

        def fsync(fd):
            synced.append(fd)
            return real_fsync(fd)
        payload = {"005930.KS": {"symbol": "005930", "name": "삼성전자", "position_qty": 13}}
        with patch.object(daytrade_engine.os, "replace", side_effect=replace), \
                patch.object(daytrade_engine.os, "fsync", side_effect=fsync):
            self.engine._save_state_map(payload)
        self.assertEqual(len(replaced), 1)
        src, dst = replaced[0]
        self.assertEqual(dst, self.path)
        self.assertEqual(os.path.dirname(src), os.path.dirname(self.path))  # same folder: an atomic rename
        self.assertTrue(src.endswith(".tmp"))
        self.assertEqual(len(synced), 1)
        self.fs.write.json.assert_not_called()
        with open(self.path) as handle:
            self.assertEqual(handle.read(), json.dumps(payload, indent=4))  # fs.write.json's text (ASCII)
        self.assertEqual(self._leftovers(), [])
        self.assertEqual(self.engine.logs, [])

    def test_a_failed_write_leaves_the_old_ledger_whole(self):
        old = json.dumps({"000660.KS": {"symbol": "000660", "position_qty": 3}}, indent=4)
        self._write_ledger(old)
        with patch.object(daytrade_engine.os, "fsync", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                self.engine._save_state_map({"005930.KS": {"symbol": "005930"}})
        with open(self.path) as handle:
            self.assertEqual(handle.read(), old)
        self.assertEqual(self._leftovers(), [])
        self.fs.write.json.assert_not_called()

    def test_a_busy_ledger_is_retried_briefly(self):
        real_replace = os.replace
        attempts = []

        def flaky(src, dst):
            attempts.append(src)
            if len(attempts) < 3:
                raise PermissionError(13, "The process cannot access the file")
            return real_replace(src, dst)
        with patch.object(daytrade_engine.os, "replace", side_effect=flaky), \
                patch.object(daytrade_engine._clock, "sleep") as sleep:
            self.engine._save_state_map({"005930.KS": {"symbol": "005930"}})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleep.call_count, 2)
        self.fs.write.json.assert_not_called()
        self.assertEqual(list(self._ledger()), ["005930.KS"])
        self.assertEqual(self.engine.logs, [])

    def test_a_ledger_held_open_falls_back_to_the_old_write_and_says_so(self):
        attempts = []

        def refused(src, dst):
            attempts.append(src)
            raise PermissionError(13, "The process cannot access the file")
        with patch.object(daytrade_engine.os, "replace", side_effect=refused), \
                patch.object(daytrade_engine._clock, "sleep") as sleep:
            self.engine._save_state_map({"005930.KS": {"symbol": "005930"}})
        self.assertEqual(len(attempts), self.engine._STATE_REPLACE_ATTEMPTS)
        self.assertEqual(sleep.call_count, self.engine._STATE_REPLACE_ATTEMPTS - 1)
        self.fs.write.json.assert_called_once()
        self.assertEqual(self.fs.write.json.call_args.args[0], self.engine._state_path())
        self.assertEqual(list(self._ledger()), ["005930.KS"])  # the save is not lost
        self.assertEqual(self._leftovers(), [])
        warnings = [message for level, message in self.engine.logs if level == "warning"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("기존 방식", warnings[0])

    def test_when_the_old_write_fails_too_the_save_is_kept_for_recovery(self):
        real_replace = os.replace
        payload = {"005930.KS": {"symbol": "005930", "position_qty": 13}}

        def refused(src, dst):
            if dst == self.path:
                raise PermissionError(13, "The process cannot access the file")
            return real_replace(src, dst)
        self.fs.write.json.side_effect = OSError(28, "No space left on device")
        with patch.object(daytrade_engine.os, "replace", side_effect=refused), \
                patch.object(daytrade_engine._clock, "sleep"):
            with self.assertRaises(OSError) as raised:
                self.engine._save_state_map(payload)
        kept = f"{self.path}.unsaved-{self.engine._now().strftime('%Y%m%d-%H%M%S')}"
        self.assertEqual(raised.exception.state_kept_path, kept)
        with open(kept) as handle:
            self.assertEqual(json.loads(handle.read()), payload)  # this save, whole
        self.assertEqual(self._leftovers(), [])
        errors = [message for level, message in self.engine.logs if level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn(os.path.basename(kept), errors[0])

    def test_if_even_the_move_fails_the_temporary_file_stays(self):
        self.fs.write.json.side_effect = OSError(28, "No space left on device")
        with patch.object(daytrade_engine.os, "replace", side_effect=PermissionError(13, "denied")), \
                patch.object(daytrade_engine._clock, "sleep"):
            with self.assertRaises(OSError) as raised:
                self.engine._save_state_map({"005930.KS": {"symbol": "005930"}})
        self.assertEqual(self._leftovers(), [os.path.basename(raised.exception.state_kept_path)])


class ReviewSyncBuyRaceTests(unittest.TestCase):
    """SyncVsBuySaveProbe: the engine's buy fill is stored between the
    balance sync's read and its save. The sync, which read no evidence,
    must not zero it and mark it as the user's own."""
    BALANCE = [{"symbol": "233740", "qty": 10, "avg_price": 10000.0, "current_price": 10000.0}]

    def _racing(self, engine, landed):
        real_save = engine._save_broker_sync

        def save(before_map, after_map, **kwargs):
            engine._save_state_map(landed)  # stored by the order path meanwhile
            return real_save(before_map, after_map, **kwargs)
        engine._save_broker_sync = save

    def test_an_engine_buy_stored_meanwhile_is_not_marked(self):
        empty_row = {"symbol": "233740", "market": "KS", "strategy_id": "vrev", "position_qty": 0, "orders": []}
        engine, store = _live_engine({"233740.KS": empty_row}, self.BALANCE, UNLOCKED)
        engine._notify_owner = Mock(return_value=True)
        self._racing(engine, {"233740.KS": _bought("233740", 10, 10000.0)})
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        row = store()["233740.KS"]
        self.assertEqual(row["position_qty"], 10)
        self.assertFalse(row.get("broker_unmanaged_position"))
        self.assertEqual([(r["action"], r["status"]) for r in row["orders"]], [("BUY1", "FILLED")])
        self.assertFalse(any("개인 보유" in message for _level, message in engine.logs))
        engine._notify_owner.assert_not_called()
        # The next sync reads the buy and keeps it managed.
        del engine._save_broker_sync
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        row = store()["233740.KS"]
        self.assertEqual(row["position_qty"], 10)
        self.assertFalse(row.get("broker_unmanaged_position"))
        engine._notify_owner.assert_not_called()

    def test_a_row_the_order_path_created_meanwhile_is_not_logged_as_marked(self):
        engine, store = _live_engine({}, self.BALANCE, UNLOCKED)
        engine._notify_owner = Mock(return_value=True)
        self._racing(engine, {"233740.KS": _bought("233740", 10, 10000.0)})
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        self.assertEqual(store()["233740.KS"]["position_qty"], 10)
        self.assertFalse(any("개인 보유" in message for _level, message in engine.logs))
        engine._notify_owner.assert_not_called()

    def test_without_new_evidence_the_mark_is_still_stored(self):
        empty_row = {"symbol": "233740", "market": "KS", "strategy_id": "vrev", "position_qty": 0, "orders": []}
        engine, store = _live_engine({"233740.KS": empty_row}, self.BALANCE, UNLOCKED)
        engine._notify_owner = Mock(return_value=True)
        touched = dict(empty_row, last_exit_watch_at="2026-05-26 09:59:59")  # another writer, no evidence
        self._racing(engine, {"233740.KS": touched})
        with _live():
            engine._sync_broker_positions(market_filter="KS")
        row = store()["233740.KS"]
        self.assertTrue(row["broker_unmanaged_position"])
        self.assertEqual(row["broker_unmanaged_qty"], 10)
        self.assertEqual(row["last_exit_watch_at"], "2026-05-26 09:59:59")
        engine._notify_owner.assert_called_once()


if __name__ == "__main__":
    unittest.main()
