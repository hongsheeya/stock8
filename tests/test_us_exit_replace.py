"""US exit cancel/replace: an automatic exit resting above the market.

12-04 PAPER SMX (159 shares, avg $4.63, times KST). A US "market" exit is a
limit at the decision price -1%. The 05:41 SELL_FULL (0000040374) went out at
$4.71 while SMX traded $4.47-4.52 and never filled; the 23:36 SELL_STOP_LOSS
(0000035699) went out at $3.98 and SMX fell to $3.58 within the minute.
Neither was cancelled, so the position stayed open and every later exit
waited behind them. The 23:30 session change also dropped 0000040374 from
tracking without any broker answer.

12-05 review: a cancelled exit is sent again only after a second look at the
broker row and a fresh balance read; a signal pass never stores over order
work the exit watch did meanwhile; pending orders end by 20:30 ET after
placement (or 18 h); LIVE follows up the orders its exit watch does not visit.

Offline only: no broker connection, no orders.
"""
import contextlib
import copy
import datetime
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_daytrade_engine_regressions import _StrategyStub, _engine_with_state, daytrade_engine
from test_kis_api_buying_power import _StructStub as _KisStructStub, kis_api
from test_vrev_execution_timing import module as daytrade_module

ENGINE = daytrade_engine.DomesticDaytradeEngine
STOP_PLACED = "2026-12-04 23:36:04"   # SELL_STOP_LOSS 0000035699, 09:36 ET (Fri)
FLAT_PLACED = "2026-12-04 05:41:21"   # SELL_FULL 0000040374, 15:41 ET (Thu)


def _when(stamp, seconds=0):
    return datetime.datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S") + datetime.timedelta(seconds=seconds)


def _clear_books():
    ENGINE._US_ROW_HANDOFF.clear()
    ENGINE._US_FOLLOWUP_LAST_READ.clear()


def _smx(order_no="0000035699", placed=STOP_PLACED, decision=4.0201, action="SELL_STOP_LOSS", **extra):
    row = dict(symbol="SMX", market="US", name="SMX", strategy_id="us_premarket", seed=5000000.0,
               position_qty=159, avg_price=4.63, realized_profit=0.0, session_date="2026-12-04",
               buy1_used=True, buy2_used=True, last_price=decision,
               pending_sell_order_no=order_no, pending_sell_price=decision, pending_sell_qty=159,
               pending_sell_type=action, pending_sell_placed_at=placed,
               pending_sell_position_before=159, pending_sell_entry_avg=4.63,
               orders=[dict(timestamp=placed, action=action, qty=159, price=decision, order_no=order_no,
                            status="PENDING", filled_qty=0, filled_price=0.0)])
    row.update(extra)
    return row


def _row(status="PENDING", filled=0, price=0.0, order_no="35699", order_price=3.98, order_qty=159,
         symbol="SMX", side="SELL"):
    """A KIS order-history row as kis_api._normalize_overseas_ccnl_row returns it."""
    return dict(order_no=order_no, symbol=symbol, side=side, action=side, status=status,
                ord_qty=order_qty, order_qty=order_qty, order_price=order_price,
                filled_qty=filled, filled_price=price)


class _Base(unittest.TestCase):
    def setUp(self):
        _clear_books()
        self.addCleanup(_clear_books)

    def _live(self):
        """Run as the LIVE process (_PAPER_MODE False)."""
        for name, value in (("_PAPER_MODE", False), ("_PAPER_CONTINUOUS", False)):
            patcher = patch.object(daytrade_engine, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, state, now=None, quote=3.58, rows=None, configs=None, held=159, live=False, others=None):
        if live:
            self._live()
        states = {"SMX.US": state} if state is not None else {}
        states.update(others or {})
        engine, saved = _engine_with_state(states, [], configs=configs)
        engine.struct.live_data_scope = "acct-test"
        self.saved = saved
        self.clock = [now or _when(STOP_PLACED, 66)]
        engine._now = lambda: self.clock[0]
        engine._timestamp = lambda: self.clock[0].strftime("%Y-%m-%d %H:%M:%S")
        engine._us_exchange = lambda _symbol: "NASD"
        engine._is_infinite_buy_symbol = lambda *_a, **_k: False
        engine._invalidate_kis_cache = lambda: None
        self.logs = []
        engine._append_runtime_log = lambda level, message, **_k: self.logs.append((level, message))
        self.trade_log = []
        engine.struct.db = lambda _name: Mock(rows=lambda **_q: [], insert=self.trade_log.append)
        self.quote = quote
        self.rows = [_row()] if rows is None else rows
        self.held = held
        self.options = []
        self.history_options = []   # the request options each order-history read ran under
        active = []
        broker = Mock()

        @contextlib.contextmanager
        def request_options(**kwargs):
            self.options.append(kwargs)
            active.append(kwargs)
            try:
                yield
            finally:
                active.pop()

        def history(**_k):
            self.history_options.append(dict(active[-1]) if active else {})
            return self._raise_or(copy.deepcopy(self.rows), self.rows)

        broker.request_options = request_options
        broker.get_current_price.side_effect = lambda *_a, **_k: self._raise_or({"price": self.quote}, self.quote)
        broker.get_overseas_order_history.side_effect = history
        broker.get_balance.side_effect = lambda **_k: self._raise_or(
            {"holdings": [{"symbol": "SMX", "qty": self.held}]}, self.held)
        broker.cancel_overseas_order.return_value = {"submitted": True, "confirmed": False}
        broker.sell_order.return_value = {"order_no": "0000036001", "order_type": "MARKET"}
        engine._broker = lambda: broker
        self.engine, self.broker = engine, broker
        return engine, broker

    @staticmethod
    def _raise_or(value, probe):
        if isinstance(probe, Exception):
            raise probe
        return value

    def at(self, seconds=0):
        """Advance the clock, then run one exit-watch cancel/replace check."""
        self.clock[0] += datetime.timedelta(seconds=seconds)
        return self.engine._us_exit_replace_check("SMX")

    def state(self):
        return self.saved()["SMX.US"]

    def sync(self, seconds=0):
        """Advance the clock, then the exit's own pending-sell sync (signal
        path). The sync stores its result itself."""
        self.clock[0] += datetime.timedelta(seconds=seconds)
        return self.engine._sync_us_pending_order(self.state(), "SMX", "SELL")

    def request_cancel(self):
        self.assertEqual(self.at(0), "below_limit")      # first fresh quote below the limit
        return self.at(35)                                # still below 35 s later

    def confirm_cancel(self, rows):
        """The broker's end row, read on a later pass, then looked at again
        16 s later; returns the second outcome."""
        self.rows = rows
        self.assertEqual(self.sync(15), "open")           # first sighting: nothing is released yet
        self.assertIn("pending_sell_cancel_seen_at", self.state())
        return self.sync(16)

    def resell(self, signal_price, action="SELL_STOP_LOSS", qty=159):
        """The next exit-watch pass: the strategy's exit signal at the
        balance price (current_price_override), through execute_live."""
        engine = self.engine
        state = self.state()
        status = dict(state=state, signal=dict(action=action, order_qty=qty, current_price=signal_price,
                                              reason="자동 손절가 확인 (평단가 -10.0%)", price_source="kis_broker_balance"),
                      runtime={"risk_status": "SAFE"})
        engine.signal_status = Mock(return_value=status)
        engine._compact_runtime_meta = lambda *args: {}
        store, key = engine._account_halt_key("US")
        store.pop(key, None)  # a halt left by another test must not block this sell
        with patch.object(daytrade_engine, "_PAPER_MODE", True), patch.object(daytrade_engine, "_PAPER_CONTINUOUS", True):
            return engine.execute_live("SMX", market="US", seed=1000, strategy_id="us_premarket", allow_buy=False,
                                       sync_broker=False, current_price_override=signal_price, precomputed_status=status)


class SmxReplayTests(_Base):
    def test_exit_above_the_market_is_cancelled_then_resold_at_the_current_price(self):
        cases = (
            # order, placed, decision, action, quote at cancel, quote at resell, new limit
            ("0000035699", STOP_PLACED, 4.0201, "SELL_STOP_LOSS", 3.58, 3.52, 3.48),
            ("0000040374", FLAT_PLACED, 4.7589, "SELL_FULL", 4.50, 4.48, 4.44),
        )
        for order_no, placed, decision, action, cancel_quote, resell_quote, new_limit in cases:
            with self.subTest(order_no=order_no):
                _clear_books()
                limit = round(decision * 0.99, 2)
                self._engine(_smx(order_no, placed, decision, action), now=_when(placed, 66), quote=cancel_quote,
                             rows=[_row(order_no=order_no, order_price=limit)])
                self.assertEqual(self.request_cancel(), "cancel_requested")
                self.broker.cancel_overseas_order.assert_called_once_with(order_no, "SMX", 159, exchange="NASD")
                state = self.state()
                # Requested is not cancelled: the order still holds the shares.
                self.assertEqual(state["pending_sell_order_no"], order_no)
                self.assertEqual((state["pending_sell_cancel_requested_order"], state["pending_sell_cancel_attempts"],
                                  state["pending_sell_cancel_error"]), (order_no, 1, ""))
                self.assertEqual(self.sync(), "open")
                self.assertEqual(self.broker.get_overseas_order_history.call_count, 1)  # the check's row, reused
                self.assertEqual(self.at(15), "cancel_wait")
                self.broker.cancel_overseas_order.assert_called_once()

                # The broker's CANCELLED row is read twice, 16 s apart, and the
                # balance (read past the PAPER cache) still holds the shares.
                self.assertEqual(self.confirm_cancel([_row("CANCELLED", order_no=order_no, order_price=limit)]),
                                 "cancelled")
                self.broker.get_balance.assert_called_once_with(exchange="NASD")
                self.assertIn({"timeout": 5, "retries": 0, "fresh": True}, self.options)
                state = self.state()
                self.assertEqual(state["pending_sell_order_no"], "")
                self.assertEqual(state["orders"][-1]["status"], "CANCELLED")
                self.assertEqual(state["position_qty"], 159)
                self.assertFalse([k for k in state if k.startswith("pending_sell_cancel")])

                # Next pass: the exit is sent again from the current quote, not
                # from the balance price that sat above the market.
                self.quote = resell_quote
                self.clock[0] += datetime.timedelta(seconds=10)
                result = self.resell(decision, action=action)
                self.assertTrue(result.get("submitted"), result)
                self.broker.sell_order.assert_called_once_with("SMX", 159, price=new_limit, order_type="MARKET",
                                                               exchange="NASD")
                state = self.state()
                self.assertEqual(state["pending_sell_order_no"], "0000036001")
                self.assertEqual(state["pending_sell_limit_price"], new_limit)
                self.assertEqual(state["pending_sell_replaces"], order_no)
                self.assertFalse([k for k in state if k.startswith("us_exit_replace_") and k not in
                                  ("us_exit_replace_day", "us_exit_replace_count")])
                self.assertEqual(state["us_exit_replace_count"], 1)
                self.assertTrue(any("재주문" in message for _level, message in self.logs))

    def test_an_ordinary_exit_keeps_the_signal_price(self):
        self._engine(_smx(pending_sell_order_no="", pending_sell_type="", orders=[]), quote=3.0)
        self.assertTrue(self.resell(4.0201).get("submitted"))
        self.broker.sell_order.assert_called_once_with("SMX", 159, price=3.98, order_type="MARKET", exchange="NASD")
        self.broker.get_current_price.assert_not_called()
        self.assertEqual(self.state()["pending_sell_limit_price"], 3.98)
        self.assertNotIn("pending_sell_replaces", self.state())

    def test_a_new_exit_starts_without_an_earlier_orders_fields(self):
        stale = dict(pending_sell_order_no="", pending_sell_type="", orders=[], pending_sell_forced=True,
                     pending_sell_cancel_requested_order="0000035699", pending_sell_cancel_attempts=3,
                     pending_sell_cancel_seen_at="2026-12-04 23:40:00", pending_sell_below_limit_since="2026-12-04 23:39:00")
        self._engine(_smx(**stale))
        self.assertTrue(self.resell(4.0201).get("submitted"))
        state = self.state()
        for key in ("pending_sell_forced", "pending_sell_cancel_requested_order", "pending_sell_cancel_attempts",
                    "pending_sell_cancel_seen_at", "pending_sell_below_limit_since"):
            self.assertNotIn(key, state)


class CancelFailureTests(_Base):
    def test_failed_cancel_request_is_retried_and_never_frees_the_shares(self):
        self._engine(_smx())
        self.broker.cancel_overseas_order.side_effect = [RuntimeError("해외 주문 취소 실패: 초당 거래건수를 초과하였습니다"),
                                                         {"submitted": True}]
        self.assertEqual(self.request_cancel(), "cancel_failed")
        state = self.state()
        self.assertEqual(state["pending_sell_order_no"], "0000035699")
        self.assertIn("초당", state["pending_sell_cancel_error"])
        self.assertEqual(self.sync(), "open")
        self.assertEqual(self.at(15), "cancel_wait")
        self.assertEqual(self.at(20), "cancel_requested")      # a new read still lists it open
        self.assertEqual(self.broker.cancel_overseas_order.call_count, 2)
        self.assertEqual((self.state()["pending_sell_cancel_attempts"], self.state()["pending_sell_cancel_error"]), (2, ""))
        self.assertEqual(self.state()["us_exit_replace_count"], 1)  # one order, one replacement slot
        self.broker.sell_order.assert_not_called()

    def test_failed_or_empty_order_query_is_no_evidence(self):
        for rows, expected in ((TimeoutError("timeout"), "query_failed"), ([], "not_listed"),
                               ([_row(order_no="99999")], "not_listed")):
            with self.subTest(expected=expected, rows=rows):
                _clear_books()
                self._engine(_smx(), rows=rows)
                self.assertEqual(self.request_cancel(), expected)
                self.broker.cancel_overseas_order.assert_not_called()
                self.assertEqual(self.sync(), "open")
                self.assertEqual(self.sync(15), "open")
                self.assertEqual(self.state()["pending_sell_order_no"], "0000035699")
                self.assertNotIn("pending_sell_cancel_requested_order", self.state())
                self.broker.sell_order.assert_not_called()


class FillDuringCancelTests(_Base):
    def test_fill_reported_after_the_cancel_request_is_booked_and_not_resold(self):
        self._engine(_smx())
        self.assertEqual(self.request_cancel(), "cancel_requested")
        # KIS filled it before the cancel took: the cancel is refused and the
        # history shows the whole order filled. Nothing is left to send again.
        self.broker.cancel_overseas_order.side_effect = RuntimeError("해외 주문 취소 실패: 정정취소 가능수량이 없습니다")
        self.rows = [_row("FILLED", filled=159, price=3.97)]
        self.assertEqual(self.sync(15), "filled")
        state = self.state()
        self.assertEqual((state["position_qty"], state["pending_sell_order_no"]), (0, ""))
        self.assertAlmostEqual(state["realized_profit"], (3.97 - 4.63) * 159, places=4)
        self.assertEqual([row["filled_qty"] for row in self.trade_log if row.get("action") != "PENDING"], [159])
        self.assertFalse([k for k in state if k in ("us_exit_replace_order", "us_exit_replace_quote")])
        self.assertTrue(any("다시 내지 않습니다" in message for _level, message in self.logs))
        self.broker.get_balance.assert_not_called()
        self.assertEqual(self.at(120), "none")
        self.broker.cancel_overseas_order.assert_called_once()
        self.broker.sell_order.assert_not_called()

    def test_fill_seen_by_the_check_itself_needs_no_cancel(self):
        self._engine(_smx())
        self.assertEqual(self.at(0), "below_limit")
        self.rows = [_row("FILLED", filled=159, price=3.97)]
        self.assertEqual(self.at(35), "filled")
        self.broker.cancel_overseas_order.assert_not_called()
        self.assertEqual((self.state()["position_qty"], self.state()["pending_sell_order_no"]), (0, ""))


class PartialFillTests(_Base):
    def test_partial_fill_then_cancel_resells_only_what_is_left(self):
        self._engine(_smx(), rows=[_row("PARTIAL", filled=59, price=3.97)], held=100)
        self.assertEqual(self.request_cancel(), "cancel_requested")
        self.broker.cancel_overseas_order.assert_called_once_with("0000035699", "SMX", 100, exchange="NASD")
        self.assertEqual(self.state()["orders"][-1]["filled_qty"], 59)
        self.assertEqual(self.state()["position_qty"], 159)  # nothing booked before the final row
        # After the cancel KIS lists no unfilled quantity: normalized as FILLED
        # with the 59 shares that did fill.
        self.assertEqual(self.confirm_cancel([_row("FILLED", filled=59, price=3.97)]), "filled")
        state = self.state()
        self.assertEqual((state["position_qty"], state["pending_sell_order_no"]), (100, ""))
        self.assertAlmostEqual(state["realized_profit"], (3.97 - 4.63) * 59, places=4)
        self.assertEqual([row["filled_qty"] for row in self.trade_log if row.get("action") != "PENDING"], [59])
        self.assertTrue(any("남은 100주" in message for _level, message in self.logs))
        self.quote = 3.52
        self.assertTrue(self.resell(4.0201).get("submitted"))
        self.broker.sell_order.assert_called_once_with("SMX", 100, price=3.48, order_type="MARKET", exchange="NASD")

    def test_a_cancelled_row_with_a_partial_fill_books_it_too(self):
        self._engine(_smx(), rows=[_row("PARTIAL", filled=59, price=3.97)], held=100)
        self.request_cancel()
        self.assertEqual(self.confirm_cancel([_row("CANCELLED", filled=59, price=3.97)]), "cancelled")
        self.assertEqual(self.state()["position_qty"], 100)


class CancelConfirmTests(_Base):
    def test_a_changed_fill_on_the_second_look_starts_over(self):
        self._engine(_smx(), held=100)
        self.request_cancel()
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.sync(15), "open")
        self.rows = [_row("FILLED", filled=59, price=3.97)]       # 59 shares filled after all
        self.assertEqual(self.sync(16), "open")
        self.assertEqual(self.state()["pending_sell_cancel_seen_filled"], 59)
        self.assertTrue(any("0주 → 59주" in message for _level, message in self.logs))
        self.broker.get_balance.assert_not_called()
        self.assertEqual(self.sync(16), "filled")
        self.assertEqual(self.state()["position_qty"], 100)

    def test_a_failed_or_short_balance_holds_the_rest(self):
        self._engine(_smx())
        self.request_cancel()
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.sync(15), "open")
        self.held = TimeoutError("balance timeout")
        self.assertEqual(self.sync(16), "open")
        self.assertTrue(any(level == "warning" and "잔고 조회에 실패" in message for level, message in self.logs))
        self.held = 50                                             # fewer shares than the order left
        self.assertEqual(self.sync(16), "open")
        self.assertTrue(any(level == "warning" and "50주" in message for level, message in self.logs))
        self.assertEqual(self.state()["pending_sell_order_no"], "0000035699")
        self.held = 159
        self.assertEqual(self.sync(16), "cancelled")
        self.broker.sell_order.assert_not_called()

    def test_an_open_row_after_an_end_row_proves_nothing(self):
        self._engine(_smx())
        self.request_cancel()
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.sync(15), "open")
        self.rows = [_row("PENDING")]                              # listed open again
        self.assertEqual(self.sync(16), "open")
        self.assertNotIn("pending_sell_cancel_seen_at", self.state())
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.sync(16), "open")                    # a first sighting again
        self.assertEqual(self.sync(16), "cancelled")

    def test_the_check_never_cancels_again_while_a_cancel_is_being_confirmed(self):
        self._engine(_smx())
        self.request_cancel()
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.sync(15), "open")
        self.assertEqual(self.at(100), "cancel_confirming")
        self.broker.cancel_overseas_order.assert_called_once()

    def test_a_cancelled_row_seen_first_by_the_check_is_not_cancelled_again(self):
        self._engine(_smx())
        self.request_cancel()
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.at(91), "cancel_confirming")         # the recheck read the end row
        self.broker.cancel_overseas_order.assert_called_once()
        self.assertEqual(self.sync(16), "cancelled")


class CapTests(_Base):
    def test_cancel_requests_per_order_stop_at_the_cap(self):
        self._engine(_smx())
        self.assertEqual(self.request_cancel(), "cancel_requested")
        self.assertEqual(self.at(60), "cancel_wait")          # accepted: wait for the broker
        self.assertEqual(self.at(31), "cancel_requested")     # still listed open after 90 s
        self.assertEqual(self.at(91), "cancel_requested")
        self.assertEqual(self.at(91), "cancel_capped")
        self.assertEqual(self.at(600), "cancel_capped")
        self.assertEqual(self.broker.cancel_overseas_order.call_count, self.engine._US_EXIT_CANCEL_MAX_ATTEMPTS)
        self.assertEqual(self.state()["us_exit_replace_count"], 1)
        self.assertEqual(self.state()["pending_sell_order_no"], "0000035699")
        self.assertTrue(any("더 요청하지 않습니다" in message for _level, message in self.logs))

    def test_replacements_per_symbol_per_session_stop_at_the_cap(self):
        cap = ENGINE._US_EXIT_REPLACE_MAX_PER_DAY
        self._engine(_smx(us_exit_replace_day="2026-12-04", us_exit_replace_count=cap))
        self.assertEqual(self.at(0), "replace_capped")
        self.broker.get_current_price.assert_not_called()
        self.broker.cancel_overseas_order.assert_not_called()
        # A previous session's count does not carry over.
        self._engine(_smx(us_exit_replace_day="2026-12-03", us_exit_replace_count=cap))
        self.assertEqual(self.request_cancel(), "cancel_requested")
        self.assertEqual((self.state()["us_exit_replace_day"], self.state()["us_exit_replace_count"]), ("2026-12-04", 1))

    def test_loop_of_stuck_replacements_ends_at_the_daily_cap(self):
        cap = ENGINE._US_EXIT_REPLACE_MAX_PER_DAY
        self._engine(_smx())
        for cycle in range(cap + 1):
            order_no = self.state()["pending_sell_order_no"]
            limit = self.state().get("pending_sell_limit_price", 3.98)
            self.rows = [_row(order_no=order_no.lstrip("0"), order_price=limit)]
            self.quote = round(limit * 0.95, 2)  # the market keeps falling under each limit
            outcome = self.request_cancel() if cycle < cap else self.at(0)
            if cycle == cap:
                self.assertEqual(outcome, "replace_capped")
                break
            self.assertEqual(outcome, "cancel_requested")
            self.assertEqual(self.confirm_cancel([_row("CANCELLED", order_no=order_no.lstrip("0"))]), "cancelled")
            self.broker.sell_order.return_value = {"order_no": f"00000370{cycle:02d}"}
            self.assertTrue(self.resell(4.0201).get("submitted"))
            self.clock[0] += datetime.timedelta(seconds=61)
        self.assertEqual(self.broker.cancel_overseas_order.call_count, cap)
        self.assertEqual(self.broker.sell_order.call_count, cap)
        self.assertEqual(self.state()["pending_sell_order_no"], f"00000370{cap - 1:02d}")  # the last one rests


class GuardTests(_Base):
    def test_outside_the_real_regular_session_nothing_is_cancelled(self):
        # PAPER runs "continuously", but a day order only fills 09:30-16:00 ET.
        for now in (_when("2026-12-05 06:30:00"),    # 16:30 ET Fri: after the close
                    _when("2026-12-04 22:00:00"),    # 08:00 ET: pre-market
                    _when("2026-12-05 23:40:00")):   # 09:40 ET Saturday
            with self.subTest(now=now):
                self._engine(_smx(pending_sell_placed_at="2026-12-04 05:00:00"), now=now)
                self.assertEqual(self.at(0), "market_closed")
                self.broker.get_current_price.assert_not_called()

    def test_young_orders_and_marketable_limits_are_left_alone(self):
        self._engine(_smx(), now=_when(STOP_PLACED, 30))
        self.assertEqual(self.at(0), "young")
        self.broker.get_current_price.assert_not_called()
        self.assertEqual(self.at(30), "below_limit")
        self.quote = 3.98                                    # back at the limit
        self.assertEqual(self.at(15), "marketable")
        self.assertNotIn("pending_sell_below_limit_since", self.state())
        self.quote = 3.58
        self.assertEqual(self.at(15), "below_limit")         # the 30 s count starts over
        self.assertEqual(self.at(15), "below_limit")
        self.assertEqual(self.at(16), "cancel_requested")

    def test_a_below_limit_clock_from_another_session_starts_over(self):
        for since in ("2026-12-04 05:50:00",    # 15:50 ET the day before (a carried order)
                      "2026-12-04 23:20:00"):   # 09:20 ET today, before the open
            with self.subTest(since=since):
                self._engine(_smx(pending_sell_below_limit_since=since))
                self.assertEqual(self.at(0), "below_limit")
                self.assertEqual(self.state()["pending_sell_below_limit_since"], self.clock[0].strftime("%Y-%m-%d %H:%M:%S"))
                self.broker.get_overseas_order_history.assert_not_called()
                self.assertEqual(self.at(35), "cancel_requested")

    def test_an_unknown_quote_neither_starts_nor_resets_the_clock(self):
        self._engine(_smx())
        self.assertEqual(self.at(0), "below_limit")
        self.quote = TimeoutError("quote timeout")
        self.assertEqual(self.at(15), "no_quote")
        self.quote = 0.0
        self.assertEqual(self.at(5), "no_quote")
        self.broker.cancel_overseas_order.assert_not_called()
        self.quote = 3.58
        self.assertEqual(self.at(15), "cancel_requested")

    def test_broker_limit_at_or_below_the_quote_is_not_cancelled(self):
        self._engine(_smx(), rows=[_row(order_price=3.50)])
        self.assertEqual(self.request_cancel(), "marketable")
        self.broker.cancel_overseas_order.assert_not_called()

    def test_only_automatic_exits_qualify(self):
        for extra in (dict(pending_sell_type="SELL_MANUAL_NOW"), dict(pending_sell_type="SELL_MOC"),
                      dict(pending_sell_type=""), dict(pending_sell_type="JACKPOT"),
                      dict(pending_sell_forced=True), dict(pending_buy_order_no="0000030001")):
            with self.subTest(extra=extra):
                self._engine(_smx(**extra))
                self.assertEqual(self.at(0), "none")
                self.broker.get_current_price.assert_not_called()

    def test_switch_is_on_by_default_in_live_and_paper(self):
        for paper in (True, False):
            with self.subTest(paper=paper), patch.object(daytrade_engine, "_PAPER_MODE", paper):
                self._engine(_smx())
                self.assertTrue(self.engine._us_exit_replace_enabled())
        self._engine(_smx(), configs={"daytrade_us_exit_replace_enabled": "false"})
        self.assertEqual(self.at(0), "off")
        self._engine(_smx())
        self.engine._is_infinite_buy_symbol = lambda *_a, **_k: True
        self.assertEqual(self.at(0), "excluded")
        self.broker.get_current_price.assert_not_called()

    def test_a_busy_order_lock_skips_the_pass(self):
        self._engine(_smx())
        lock = self.engine._global_lock("order:US:SMX")
        lock.acquire()
        try:
            import threading
            result = []
            worker = threading.Thread(target=lambda: result.append(self.engine._us_exit_replace_check("SMX")))
            worker.start()
            worker.join(5)
            self.assertEqual(result, ["busy"])
        finally:
            lock.release()


class RowReuseTests(_Base):
    def test_the_same_pass_reuses_the_checks_row_once(self):
        self._engine(_smx(), rows=[_row(order_price=3.50)])   # marketable at the broker: no cancel
        self.assertEqual(self.request_cancel(), "marketable")
        self.assertEqual(self.broker.get_overseas_order_history.call_count, 1)
        self.assertEqual(self.sync(), "open")                 # this pass's execute_live sync
        self.assertEqual(self.broker.get_overseas_order_history.call_count, 1)
        self.assertEqual(self.sync(), "open")                 # taken once: a new read
        self.assertEqual(self.broker.get_overseas_order_history.call_count, 2)

    def test_a_later_pass_or_another_thread_reads_again(self):
        self._engine(_smx(), rows=[_row(order_price=3.50)])
        self.request_cancel()
        import threading
        worker = threading.Thread(target=self.sync)
        worker.start()
        worker.join(5)
        self.assertEqual(self.broker.get_overseas_order_history.call_count, 2)
        self.request_cancel()
        self.assertEqual(self.sync(11), "open")               # older than 10 s
        self.assertEqual(self.broker.get_overseas_order_history.call_count, 4)


class ExitWatchHookTests(_Base):
    def _watch(self, state, live=False):
        self._engine(state, live=live)
        calls = []
        engine = self.engine
        engine._hard_locked = lambda: False
        engine._us_moc_enabled = lambda: False
        engine._us_market_open = lambda: True
        engine.analysis_allowed = lambda _symbol: True
        engine.active_positions = lambda **_k: [{"symbol": "SMX", "market": "US", "strategy_id": "us_premarket",
                                                 "position_qty": 159, "current_price": 4.0201}]
        engine._us_exit_replace_check = lambda symbol: calls.append(("check", symbol)) or "cancel_requested"
        engine.execute_live = lambda symbol, **kw: calls.append(("execute", symbol, kw["allow_buy"])) or \
            {"executed": False, "status": {"signal": {"action": "HOLD"}}}
        followup = engine._sync_unwatched_us_pending
        engine._sync_unwatched_us_pending = lambda: calls.append(("followup",)) or followup()
        return engine.us_execute_exit_watch(), calls

    def test_the_check_runs_before_the_exit_and_the_followup_after_it(self):
        result, calls = self._watch(_smx())
        self.assertEqual(calls, [("check", "SMX"), ("execute", "SMX", False), ("followup",)])
        self.assertEqual(result["results"][0]["exit_replace"], "cancel_requested")
        self.assertEqual(result["pending_followup"]["read"], 0)   # a held, live exit is the loop's own
        result, calls = self._watch(_smx(pending_sell_order_no="", pending_sell_type=""))
        self.assertEqual(calls, [("execute", "SMX", False), ("followup",)])

    def test_live_exit_watch_settles_a_carried_order(self):
        # LIVE, 12-04 23:40 KST: the 05:41 SELL_FULL was carried over the
        # session change; the broker never lists it, and its session ended at
        # 20:00 ET. The exit watch ends it (logged) before the next exit.
        state = _smx("0000040374", FLAT_PLACED, 4.7589, "SELL_FULL")
        result, calls = self._watch(state, live=True)
        self.assertFalse(daytrade_engine._PAPER_MODE)
        self.assertEqual(result["pending_followup"]["expired"], 1)
        stored = self.state()
        self.assertEqual(stored["pending_sell_order_no"], "")
        self.assertEqual(stored["orders"][-1]["status"], "EXPIRED_UNVERIFIED")
        self.assertEqual(stored["position_qty"], 159)              # holdings stay with the balance sync
        self.assertTrue(any(level == "warning" and "세션 종료" in message for level, message in self.logs))
        self.broker.sell_order.assert_not_called()
        self.broker.cancel_overseas_order.assert_not_called()


class LiveFollowupTests(_Base):
    """The exit watch's follow-up as the LIVE process runs it (_PAPER_MODE False)."""

    def followup(self, seconds=0):
        self.clock[0] += datetime.timedelta(seconds=seconds)
        return self.engine._sync_unwatched_us_pending()

    def test_a_carried_sell_is_settled_by_the_broker_row_or_its_expiry(self):
        carried = _smx("0000040374", FLAT_PLACED, 4.7589, "SELL_FULL")
        cases = (
            ([_row("FILLED", filled=159, price=4.49, order_no="40374")], "settled", 0, "FILLED"),
            ([_row("CANCELLED", order_no="40374")], "settled", 159, "CANCELLED"),
            ([], "expired", 159, "EXPIRED_UNVERIFIED"),
            (TimeoutError("timeout"), "expired", 159, "EXPIRED_UNVERIFIED"),  # the clock alone ends it
        )
        for rows, counter, position, status in cases:
            with self.subTest(status=status, rows=rows):
                _clear_books()
                self._engine(copy.deepcopy(carried), now=_when("2026-12-04 23:40:00"), rows=rows, live=True)
                summary = self.followup()
                self.assertEqual(summary[counter], 1, summary)
                state = self.state()
                self.assertEqual(state["pending_sell_order_no"], "")
                self.assertEqual(state["position_qty"], position)
                self.assertEqual(state["orders"][-1]["status"], status)
                fills = [row["filled_qty"] for row in self.trade_log if row.get("action") != "PENDING"]
                self.assertEqual(fills, [159] if status == "FILLED" else [])
                self.broker.sell_order.assert_not_called()
                self.broker.cancel_overseas_order.assert_not_called()

    def test_orphan_sell_and_pending_buy_are_settled_on_broker_rows(self):
        buy = dict(symbol="RIVN", market="US", strategy_id="us_premarket", position_qty=0, avg_price=0.0,
                   pending_buy_order_no="0000031001", pending_buy_action="BUY1", pending_buy_qty=10,
                   pending_buy_price=12.0, pending_buy_placed_at=STOP_PLACED, pending_buy_position_before=0,
                   orders=[dict(timestamp=STOP_PLACED, action="BUY1", qty=10, order_no="0000031001", status="PENDING")])
        orphan = _smx(position_qty=0)              # the balance sync already zeroed the sold position
        self._engine(orphan, now=_when(STOP_PLACED, 120), live=True, others={"RIVN.US": buy},
                     rows=[_row("FILLED", filled=159, price=3.97),
                           _row("FILLED", filled=10, price=12.0, order_no="31001", symbol="RIVN", side="BUY")])
        summary = self.followup()
        self.assertEqual((summary["read"], summary["settled"]), (2, 2))
        stored = self.saved()
        self.assertEqual(stored["SMX.US"]["pending_sell_order_no"], "")
        self.assertAlmostEqual(stored["SMX.US"]["realized_profit"], (3.97 - 4.63) * 159, places=4)
        self.assertEqual(stored["RIVN.US"]["pending_buy_order_no"], "")
        self.assertEqual(stored["RIVN.US"]["position_qty"], 10)
        self.assertEqual(sorted(row["filled_qty"] for row in self.trade_log if row.get("action") != "PENDING"), [10, 159])
        self.broker.sell_order.assert_not_called()

    def test_a_failed_read_is_not_no_order(self):
        self._engine(_smx(position_qty=0), now=_when(STOP_PLACED, 120), rows=TimeoutError("timeout"), live=True)
        summary = self.followup()
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(self.state()["pending_sell_order_no"], "0000035699")   # still pending, not "no order"
        self.assertEqual(self.followup(30)["failed"], 0)                         # once a minute per order
        self.assertEqual(self.followup(31)["failed"], 1)
        self.broker.sell_order.assert_not_called()
        self.broker.buy_order.assert_not_called()
        self.broker.cancel_overseas_order.assert_not_called()
        # Past 20:30 ET the clock ends it even while reads keep failing.
        self.clock[0] = _when("2026-12-05 10:31:00")                             # 20:31 ET Fri
        self.assertEqual(self.followup()["expired"], 1)
        self.assertEqual(self.state()["orders"][-1]["status"], "EXPIRED_UNVERIFIED")

    def test_reads_per_pass_are_capped(self):
        others = {}
        rows = []
        for index, symbol in enumerate(("AAA", "BBB", "CCC")):
            order_no = f"00000320{index:02d}"
            others[f"{symbol}.US"] = dict(symbol=symbol, market="US", position_qty=0, pending_buy_order_no=order_no,
                                          pending_buy_qty=1, pending_buy_placed_at=STOP_PLACED,
                                          orders=[dict(order_no=order_no, status="PENDING", qty=1)])
            rows.append(_row("PENDING", order_no=order_no.lstrip("0"), symbol=symbol, side="BUY"))
        self._engine(None, now=_when(STOP_PLACED, 120), rows=rows, live=True, others=others)
        cap = ENGINE._US_FOLLOWUP_MAX_READS
        first = self.followup()
        self.assertEqual((first["read"], first["deferred"]), (cap, 3 - cap))
        self.assertEqual(self.followup(15)["read"], 3 - cap)      # the one left out goes next
        self.assertEqual(self.followup(15)["read"], 0)            # the rest wait out their minute
        self.assertEqual(self.broker.get_overseas_order_history.call_count, 3)
        self.assertEqual(self.followup(31)["read"], cap)

    def test_paper_reconcile_and_the_followup_book_one_fill_once(self):
        self._engine(_smx(position_qty=0), now=_when(STOP_PLACED, 120), rows=[_row("FILLED", filled=159, price=3.97)])
        stored = self.saved()
        engine = self.engine
        engine._fs = lambda: SimpleNamespace(write=SimpleNamespace(json=Mock()))
        engine._data_root = lambda: "unused"
        engine._load_state_map = lambda: copy.deepcopy(stored)
        engine._save_state_map = lambda data: (stored.clear(), stored.update(copy.deepcopy(data)))
        self.assertEqual(self.engine._sync_unwatched_us_pending()["settled"], 1)
        engine.reconcile_order_history()
        self.assertEqual(stored["SMX.US"]["pending_sell_order_no"], "")
        self.assertAlmostEqual(stored["SMX.US"]["realized_profit"], (3.97 - 4.63) * 159, places=4)
        self.assertEqual([row["filled_qty"] for row in self.trade_log if row.get("action") != "PENDING"], [159])


class ExpiryDeadlineTests(_Base):
    """A pending US order's session is over 30 minutes past the first 20:00 ET
    after its placement, or 18 h after it, whichever comes first."""

    def over(self, placed, now):
        self.clock[0] = _when(now)
        return self.engine._us_pending_session_over(placed)

    def test_deadline_follows_eastern_time_across_dst(self):
        self._engine(_smx())
        cases = (
            # placed (KST), last minute still open (KST), first minute over (KST)
            ("2026-12-05 05:40:00", "2026-12-05 10:29:00", "2026-12-05 10:31:00"),  # 15:40 EST -> 20:30 EST
            ("2026-07-08 04:40:00", "2026-07-08 09:29:00", "2026-07-08 09:31:00"),  # 15:40 EDT -> 20:30 EDT
            ("2026-03-08 23:00:00", "2026-03-09 09:29:00", "2026-03-09 09:31:00"),  # DST starts that Sunday
            ("2026-11-02 00:00:00", "2026-11-02 10:29:00", "2026-11-02 10:31:00"),  # DST ends that Sunday
            ("2026-12-05 11:00:00", "2026-12-06 04:59:00", "2026-12-06 05:01:00"),  # placed after 20:00 ET: 18 h first
        )
        for placed, still_open, over in cases:
            with self.subTest(placed=placed):
                self.assertFalse(self.over(placed, still_open))
                self.assertTrue(self.over(placed, over))
        self.assertFalse(self.over("not a time", "2026-12-06 05:01:00"))

    def test_a_carried_stop_loss_no_longer_waits_past_the_next_open(self):
        # 12-05 review: an exit placed at 15:40 ET used to hold the symbol
        # until 09:40 ET the next day (18 h). Now it ends at 20:30 ET.
        self._engine(_smx())
        self.assertTrue(self.over("2026-12-05 05:40:00", "2026-12-05 23:30:00"))   # 09:30 ET next open


class RaceTests(_Base):
    """A signal pass (screen poll, entry cycle) never stores over order work
    the exit watch saved while the pass was running."""

    def run_signal(self, mid_pass=None, through_status=False):
        engine = self.engine
        daytrade_engine._USD_KRW_CACHE.clear()
        self.addCleanup(daytrade_engine._USD_KRW_CACHE.clear)
        engine._profile_for = lambda *_a, **_k: dict(daytrade_module.Daytrade.US_DEFAULT_PROFILE)
        engine._aggregate_ticks_to_candle = lambda *_a: None
        engine._market_buy_budget = lambda *_a, **_k: {"budget_total": 1000.0, "buy_budget": 0.0}

        def snapshot(*_a, **_k):
            if mid_pass:
                mid_pass()
            return ({"date": "2026-12-04", "prev_close": 4.4, "prev_close_confirmed": True, "bars": []},
                    {"close": 3.6, "open": 4.4, "high": 4.4, "low": 3.5, "vwap": 4.0, "volume": 1000,
                     "price_source": "kis_overseas_quote", "quote_prev_close": 4.4, "indicator_bar_count": 30})

        engine._latest_snapshot = snapshot
        with patch.object(_StrategyStub, "_event_filter_snapshot", create=True, return_value={"blocked": False}):
            if through_status:
                engine._guardrails = lambda *_a, **_k: {"issues": [], "warnings": [], "mode": "paper", "risk_status": "SAFE"}
                engine._load_runtime_logs = lambda: []
                return engine.signal_status("SMX", market="US", seed=1000000, strategy_id="us_premarket",
                                            sync_broker=False, allow_buy=False)
            payload = engine._signal_from_state("SMX", market="US", seed=1000000, strategy_id="us_premarket",
                                                sync_broker=False, allow_buy=False)
            engine._store_signal_state(payload["state"], payload["us_order_marks"])
            return payload

    def exit_watch_writes(self, mutate):
        def write():
            current = self.engine._load_state_map()
            mutate(current["SMX.US"])
            self.engine._save_state_map(current)
        return write

    def test_a_replacement_sent_during_the_pass_survives_it(self):
        self._engine(_smx(pending_sell_cancel_requested_order="0000035699", pending_sell_cancel_attempts=1))

        def replaced(state):
            # The exit watch confirmed 0000035699 cancelled and sent 0000036001.
            state.update(pending_sell_order_no="0000036001", pending_sell_placed_at=STOP_PLACED,
                         pending_sell_limit_price=3.48, pending_sell_replaces="0000035699")
            for key in ("pending_sell_cancel_requested_order", "pending_sell_cancel_attempts"):
                state.pop(key, None)
            state["orders"].append(dict(order_no="0000036001", action="SELL_STOP_LOSS", qty=159, status="PENDING"))

        for through_status in (False, True):
            with self.subTest(through_status=through_status):
                self._engine(_smx(pending_sell_cancel_requested_order="0000035699", pending_sell_cancel_attempts=1))
                self.rows = [_row("PENDING")]              # this pass still reads the old order open
                self.run_signal(self.exit_watch_writes(replaced), through_status=through_status)
                state = self.state()
                self.assertEqual(state["pending_sell_order_no"], "0000036001")
                self.assertEqual(state["pending_sell_replaces"], "0000035699")
                self.assertEqual(state["orders"][-1]["order_no"], "0000036001")

    def test_cancel_attempts_recorded_during_the_pass_survive_it(self):
        self._engine(_smx())

        def requested(state):
            state.update(pending_sell_cancel_requested_order="0000035699", pending_sell_cancel_attempts=1,
                         pending_sell_cancel_requested_at="2026-12-04 23:37:10", pending_sell_cancel_error="",
                         us_exit_replace_day="2026-12-04", us_exit_replace_count=1, us_exit_replace_order="0000035699",
                         us_exit_replace_quote=3.58, us_exit_replace_at="2026-12-04 23:37:10")

        payload = self.run_signal(self.exit_watch_writes(requested))
        self.assertEqual(payload["signal"]["action"], "HOLD")
        state = self.state()
        self.assertEqual((state["pending_sell_cancel_requested_order"], state["pending_sell_cancel_attempts"]),
                         ("0000035699", 1))
        self.assertEqual((state["us_exit_replace_count"], state["us_exit_replace_order"]), (1, "0000035699"))
        self.assertEqual(state["last_signal_reason"], payload["signal"]["reason"])   # the pass's own view is stored

    def test_the_pass_still_stores_its_own_release(self):
        self._engine(_smx(), rows=[_row("FILLED", filled=159, price=3.97)])
        self.run_signal()
        state = self.state()
        self.assertEqual((state["pending_sell_order_no"], state["position_qty"]), ("", 0))
        self.assertAlmostEqual(state["realized_profit"], (3.97 - 4.63) * 159, places=4)

    def test_a_stale_copy_never_releases_the_stored_order(self):
        self._engine(_smx())
        stale = self.state()
        current = self.engine._load_state_map()
        current["SMX.US"].update(pending_sell_order_no="0000036001")
        self.engine._save_state_map(current)
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.engine._sync_us_pending_order(stale, "SMX", "SELL"), "open")
        self.assertEqual(self.state()["pending_sell_order_no"], "0000036001")
        self.assertEqual(stale["pending_sell_order_no"], "0000035699")


class SessionChangeTests(unittest.TestCase):
    def setUp(self):
        _clear_books()
        self.addCleanup(_clear_books)

    def _signal(self, state, now, paper=True):
        engine, saved = _engine_with_state({"SMX.US": state}, [])
        engine.struct.live_data_scope = "acct-test"
        daytrade_engine._USD_KRW_CACHE.clear()
        self.addCleanup(daytrade_engine._USD_KRW_CACHE.clear)
        engine._now = lambda: now
        engine._timestamp = lambda: now.strftime("%Y-%m-%d %H:%M:%S")
        engine._profile_for = lambda *_a, **_k: dict(daytrade_module.Daytrade.US_DEFAULT_PROFILE)
        engine._aggregate_ticks_to_candle = lambda *_a: None
        engine._market_buy_budget = lambda *_a, **_k: {"budget_total": 1000.0, "buy_budget": 0.0}
        self.logs = []
        engine._append_runtime_log = lambda level, message, **_k: self.logs.append((level, message))
        broker = Mock()
        broker.request_options = lambda **_k: contextlib.nullcontext()
        broker.get_overseas_order_history.side_effect = TimeoutError("timeout")
        engine._broker = lambda: broker
        engine._us_exchange = lambda _symbol: "NASD"
        engine._latest_snapshot = lambda *_a, **_k: (
            {"date": "2026-12-04", "prev_close": 4.4, "prev_close_confirmed": True, "bars": []},
            {"close": 4.02, "open": 4.4, "high": 4.4, "low": 4.0, "vwap": 4.2, "volume": 1000,
             "price_source": "kis_overseas_quote", "quote_prev_close": 4.4, "indicator_bar_count": 30})
        with patch.object(daytrade_engine, "_PAPER_MODE", paper), \
                patch.object(daytrade_engine, "_PAPER_CONTINUOUS", paper), \
                patch.object(_StrategyStub, "_event_filter_snapshot", create=True, return_value={"blocked": False}):
            payload = engine._signal_from_state("SMX", market="US", seed=1000000, strategy_id="us_premarket",
                                                sync_broker=False)
            engine._store_signal_state(payload["state"], payload["us_order_marks"])
            followup = engine._sync_unwatched_us_pending()
        return engine, saved, broker, payload, followup

    def test_new_us_session_keeps_the_previous_sessions_pending_sell(self):
        # 23:36 KST: the 12-04 US session opened over the 12-03 state that
        # still waited for the 05:41 SELL_FULL. LIVE and PAPER alike.
        for paper in (True, False):
            with self.subTest(paper=paper):
                state = _smx("0000040374", FLAT_PLACED, 4.7589, "SELL_FULL", session_date="2026-12-03",
                             pending_sell_limit_price=4.71, pending_sell_cancel_requested_order="0000040374",
                             pending_sell_cancel_attempts=1, pending_sell_cancel_requested_at="2026-12-04 05:43:00",
                             pending_sell_cancel_error="")
                engine, saved, broker, payload, followup = self._signal(state, _when("2026-12-04 23:36:00"), paper)
                kept = payload["state"]
                self.assertEqual(kept["session_date"], "2026-12-04")
                for key in ("pending_sell_order_no", "pending_sell_type", "pending_sell_placed_at", "pending_sell_qty",
                            "pending_sell_price", "pending_sell_limit_price", "pending_sell_position_before",
                            "pending_sell_entry_avg", "pending_sell_cancel_requested_order",
                            "pending_sell_cancel_attempts"):
                    self.assertEqual(kept[key], state[key], key)
                # Before: the reset blanked the order and the stop-loss went
                # out on top of it. Now the exit waits for the broker's answer.
                self.assertEqual(payload["signal"]["action"], "HOLD")
                self.assertIn("SELL_FULL", payload["signal"]["reason"])
                broker.get_overseas_order_history.assert_called()
                broker.sell_order.assert_not_called()
                # Its session ended at 20:00 ET; with no broker answer (reads
                # time out) the exit watch's follow-up ends it, logged.
                self.assertEqual(followup["expired"], 1)
                stored = saved()["SMX.US"]
                self.assertEqual(stored["pending_sell_order_no"], "")
                self.assertEqual(stored["orders"][-1]["status"], "EXPIRED_UNVERIFIED")
                self.assertTrue(any(level == "warning" and "세션 종료" in message for level, message in self.logs))

    def test_pending_buy_is_kept_as_well(self):
        for paper in (True, False):
            with self.subTest(paper=paper):
                state = _smx(pending_sell_order_no="", pending_sell_type="", session_date="2026-12-03",
                             pending_buy_order_no="0000030001", pending_buy_action="BUY", pending_buy_qty=10,
                             pending_buy_placed_at="2026-12-04 23:00:00")
                _engine, saved, _broker, payload, _followup = self._signal(state, _when("2026-12-04 23:36:00"), paper)
                self.assertEqual(payload["state"]["pending_buy_order_no"], "0000030001")
                self.assertEqual(saved()["SMX.US"]["pending_buy_qty"], 10)

    def test_domestic_session_reset_is_unchanged(self):
        engine, _ = _engine_with_state({}, [])
        ks = {"symbol": "122630", "market": "KS", "pending_sell_order_no": "555", "pending_sell_type": "JACKPOT",
              "pending_buy_order_no": "556"}
        self.assertEqual(engine._session_carry_pending(ks, "KS"), {})
        self.assertEqual(engine._session_carry_pending({**ks, "market": "US"}, "US"),
                         {"pending_sell_order_no": "555", "pending_sell_type": "JACKPOT", "pending_buy_order_no": "556"})


class KisFreshReadTests(unittest.TestCase):
    def test_fresh_reads_skip_the_paper_cache_and_nested_options_keep_it(self):
        api = kis_api.KisApi(_KisStructStub())
        api._assert_safe_request = lambda *_a, **_k: None
        api._readiness_scope = lambda: "scope"
        api._us_market_quiet = lambda *_a, **_k: False
        path, tr_id, params = "/uapi/overseas-stock/v1/trading/inquire-balance", "VTTS3012R", {"OVRS_EXCG_CD": "NASD"}
        key = json.dumps(["scope", path, tr_id, params], ensure_ascii=False, sort_keys=True, default=str)

        class Sent(Exception):
            pass

        api._headers = Mock(side_effect=Sent)   # reaching the network means the cache was skipped
        with patch.object(kis_api, "PAPER_MODE", True):
            kis_api.KisApi._paper_get_cache[key] = {"ts": time.monotonic(), "data": {"rt_cd": "0", "cached": True}}
            try:
                self.assertTrue(api._send_request("GET", path, tr_id, params=params)["cached"])
                with api.request_options(timeout=5, retries=0, fresh=True):
                    with self.assertRaises(Sent):
                        api._send_request("GET", path, tr_id, params=params)
                    with api.request_options(timeout=5, retries=0):
                        with self.assertRaises(Sent):
                            api._send_request("GET", path, tr_id, params=params)
                self.assertTrue(api._send_request("GET", path, tr_id, params=params)["cached"])
            finally:
                kis_api.KisApi._paper_get_cache.pop(key, None)


class SecondLookFreshReadTests(_Base):
    """12-05 re-review 1: PAPER answers GETs from a 20 s cache; the two looks
    at a cancelled exit are 15 s apart."""

    def test_the_second_look_reads_the_order_history_past_the_cache(self):
        self._engine(_smx())
        self.assertEqual(self.request_cancel(), "cancel_requested")
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.sync(15), "open")                       # first sighting
        self.assertEqual(self.sync(16), "cancelled")                  # second look
        self.assertEqual([options.get("fresh") for options in self.history_options], [None, None, True])


class ManualSellPendingTests(_Base):
    """12-05 re-review 2: a manual sell never goes out over an order that
    still awaits its broker fill or cancel."""

    def manual(self, **state_changes):
        self._engine(_smx(**state_changes))
        engine = self.engine
        engine._feature_enabled = lambda: True
        engine._hard_locked = lambda: False
        engine._current_price = lambda *_a, **_k: 3.58
        engine._log_execution = Mock()
        engine.signal_status = Mock(return_value={})
        return engine

    def test_a_resting_us_exit_refuses_the_manual_sell(self):
        engine = self.manual()
        with self.assertRaisesRegex(Exception, r"SMX 기존 매도 주문 0000035699\(SELL_STOP_LOSS · 159주\)의 체결·취소 확인 대기 중"):
            engine.manual_sell("SMX", market="US", seed=1000, strategy_id="us_premarket")
        self.broker.sell_order.assert_not_called()
        self.broker.cancel_overseas_order.assert_not_called()          # nothing cancelled on the user's behalf
        state = self.state()
        self.assertEqual((state["position_qty"], state["pending_sell_order_no"]), (159, "0000035699"))
        self.assertTrue(any(level == "warning" and "수동 매도를 내지 않습니다" in message for level, message in self.logs))

    def test_a_pending_us_buy_does_not_block_selling_held_shares(self):
        # Order-safety review 3: a resting BUY2 must not leave the user without
        # a way out in a fall; the sell covers only the 159 shares held.
        engine = self.manual(pending_sell_order_no="", pending_sell_qty=0, pending_sell_type="",
                             pending_buy_order_no="0000036100", pending_buy_qty=20, pending_buy_action="BUY2")
        result = engine.manual_sell("SMX", market="US", seed=1000, strategy_id="us_premarket")
        self.assertTrue(result["executed"])
        self.broker.sell_order.assert_called_once()
        self.assertEqual(self.broker.sell_order.call_args[0][:2], ("SMX", 159))

    def test_a_sell_the_broker_already_closed_is_settled_and_the_manual_sell_goes_out(self):
        # The pending record is stale: the broker shows the stop-loss cancelled
        # (expired day order), so it is cleared instead of blocking.
        engine = self.manual()
        self.rows = [_row(status="CANCELLED")]
        result = engine.manual_sell("SMX", market="US", seed=1000, strategy_id="us_premarket")
        self.assertTrue(result["executed"])
        self.broker.sell_order.assert_called_once()
        self.broker.cancel_overseas_order.assert_not_called()
        self.assertEqual(self.state()["pending_sell_order_no"], "")

    def test_a_failed_look_keeps_refusing(self):
        engine = self.manual()
        self.broker.get_overseas_order_history.side_effect = TimeoutError("timeout")
        with self.assertRaisesRegex(Exception, r"체결·취소 확인 대기 중"):
            engine.manual_sell("SMX", market="US", seed=1000, strategy_id="us_premarket")
        self.broker.sell_order.assert_not_called()
        self.assertEqual(self.state()["pending_sell_order_no"], "0000035699")

    def test_without_a_pending_order_the_manual_sell_goes_out_as_before(self):
        engine = self.manual(pending_sell_order_no="", pending_sell_qty=0, pending_sell_type="", pending_sell_placed_at="")
        result = engine.manual_sell("SMX", market="US", seed=1000, strategy_id="us_premarket")
        self.assertTrue(result["executed"])
        self.broker.sell_order.assert_called_once_with("SMX", 159, price=round(3.58 * 0.99, 2), order_type="MARKET",
                                                       exchange="NASD")
        self.assertEqual(self.state()["position_qty"], 0)

    def test_a_busy_order_lock_refuses_the_manual_sell(self):
        import threading
        engine = self.manual(pending_sell_order_no="", pending_sell_qty=0, pending_sell_type="")
        lock = engine._global_lock("order:US:SMX")
        lock.acquire()
        try:
            errors = []

            def run():
                try:
                    engine.manual_sell("SMX", market="US", seed=1000, strategy_id="us_premarket")
                except Exception as exc:
                    errors.append(str(exc))

            worker = threading.Thread(target=run)
            worker.start()
            worker.join(5)
            self.assertEqual(len(errors), 1)
            self.assertIn("진행 중", errors[0])
        finally:
            lock.release()
        self.broker.sell_order.assert_not_called()

    def test_a_pending_domestic_buy_does_not_block_the_manual_sell(self):
        state = dict(symbol="005930", market="KS", name="삼성전자", strategy_id="vrev", seed=5000000.0,
                     position_qty=10, avg_price=70000.0, orders=[],
                     pending_buy_order_no="0001234", pending_buy_qty=5, pending_buy_action="BUY2")
        engine, saved = _engine_with_state({"005930.KS": state}, [])
        engine._feature_enabled = lambda: True
        engine._hard_locked = lambda: False
        engine._append_runtime_log = lambda *_a, **_k: None
        engine._current_price = lambda *_a, **_k: 70000.0
        engine._log_execution = Mock()
        engine.signal_status = Mock(return_value={})
        broker = Mock()
        broker.sell_domestic_order.return_value = {"order_no": "0005555"}
        engine._broker = lambda: broker
        engine.manual_sell("005930", market="KS")
        broker.sell_domestic_order.assert_called_once()
        self.assertEqual(broker.sell_domestic_order.call_args[0][:2], ("005930", 10))

    def test_a_pending_domestic_sell_refuses_the_manual_sell(self):
        cases = (
            (dict(pending_sell_order_no="0004321", pending_sell_qty=10, pending_sell_type="SELL_STOP_LOSS"),
             r"005930 기존 매도 주문 0004321\(SELL_STOP_LOSS · 10주\)의 체결·취소 확인 대기 중"),
        )
        for pending, message in cases:
            with self.subTest(pending=pending):
                state = dict(symbol="005930", market="KS", name="삼성전자", strategy_id="vrev", seed=5000000.0,
                             position_qty=10, avg_price=70000.0, orders=[], **pending)
                engine, saved = _engine_with_state({"005930.KS": state}, [])
                engine._feature_enabled = lambda: True
                engine._hard_locked = lambda: False
                engine._append_runtime_log = lambda *_a, **_k: None
                broker = Mock()
                engine._broker = lambda: broker
                with self.assertRaisesRegex(Exception, message):
                    engine.manual_sell("005930", market="KS")
                broker.sell_domestic_order.assert_not_called()
                broker.cancel_domestic_order.assert_not_called()
                self.assertEqual(saved()["005930.KS"]["position_qty"], 10)


class ExitHoldTests(_Base):
    """12-05 re-review 3: while the session's stop-loss cannot go out the
    state says why (HOLD reason) and the owner gets one alert per order."""

    def alerts(self):
        sent = []
        self.engine._notify_owner = lambda text: sent.append(text) or True
        return sent

    def test_the_cancel_cap_records_the_hold_and_alerts_once(self):
        self._engine(_smx())
        sent = self.alerts()
        self.assertEqual(self.request_cancel(), "cancel_requested")
        self.assertEqual(self.at(91), "cancel_requested")
        self.assertEqual(self.at(91), "cancel_requested")
        self.assertEqual(self.at(91), "cancel_capped")
        saved_at = self.state()["pending_sell_exit_hold_at"]
        self.assertEqual(self.at(600), "cancel_capped")
        state = self.state()
        self.assertIn("취소 요청 3회에도 브로커 취소 확인 없음", state["pending_sell_exit_hold_reason"])
        self.assertEqual((state["pending_sell_exit_hold_order"], state["pending_sell_exit_hold_alerted"]),
                         ("0000035699", "0000035699"))
        self.assertEqual(state["pending_sell_exit_hold_at"], saved_at)   # the same hold is not stored again
        self.assertEqual(len(sent), 1)
        self.assertIn("SMX 청산 보류 · 주문 0000035699", sent[0])

    def test_the_daily_replace_cap_records_the_hold(self):
        cap = ENGINE._US_EXIT_REPLACE_MAX_PER_DAY
        self._engine(_smx(us_exit_replace_day="2026-12-04", us_exit_replace_count=cap))
        sent = self.alerts()
        self.assertEqual(self.at(0), "replace_capped")
        self.assertIn(f"{cap}회 한도", self.state()["pending_sell_exit_hold_reason"])
        self.assertEqual(len(sent), 1)

    def test_a_failed_or_short_balance_alerts_once_and_the_release_clears_the_hold(self):
        self._engine(_smx())
        sent = self.alerts()
        self.request_cancel()
        self.rows = [_row("CANCELLED")]
        self.assertEqual(self.sync(15), "open")
        self.held = TimeoutError("balance timeout")
        self.assertEqual(self.sync(16), "open")
        self.assertIn("잔고 조회 실패", self.state()["pending_sell_exit_hold_reason"])
        self.assertEqual(self.sync(16), "open")
        self.held = 50
        self.assertEqual(self.sync(16), "open")
        self.assertIn("브로커 잔고 50주가 남은 159주보다 적음", self.state()["pending_sell_exit_hold_reason"])
        self.assertEqual(len(sent), 1)                                  # one alert per order
        self.held = 159
        self.assertEqual(self.sync(16), "cancelled")
        for key in ENGINE._US_EXIT_HOLD_KEYS:
            self.assertNotIn(key, self.state())

    def test_the_hold_reason_shows_on_the_signal(self):
        reason = "취소 요청 3회에도 브로커 취소 확인 없음 · 체결·취소 확인 또는 만료까지 손절 보류"
        self._engine(_smx(pending_sell_cancel_requested_order="0000035699", pending_sell_cancel_attempts=3,
                          pending_sell_cancel_requested_at="2026-12-04 23:37:10",
                          pending_sell_exit_hold_order="0000035699", pending_sell_exit_hold_reason=reason,
                          pending_sell_exit_hold_alerted="0000035699"))
        self.rows = [_row("PENDING")]
        payload = RaceTests.run_signal(self)
        self.assertEqual(payload["signal"]["action"], "HOLD")
        self.assertIn(f"청산 보류: {reason}", payload["signal"]["reason"])

    def test_alerts_use_the_owners_existing_webhook_or_nothing(self):
        self._engine(_smx())
        notifier = Mock()
        notifier.discord.return_value = True
        struct = self.engine.struct
        struct._current_user_id = lambda: "owner-1"
        struct.coin_alert_settings = lambda owner: {"webhook": "https://discord.com/api/webhooks/1/x" if owner == "owner-1" else ""}
        struct.model = lambda name: SimpleNamespace(shared=lambda: notifier) if name == "notifier" else None
        self.assertTrue(self.engine._notify_owner("SMX 청산 보류"))
        notifier.discord.assert_called_once_with("https://discord.com/api/webhooks/1/x", "[stock8 미장 단타·모의] SMX 청산 보류")
        struct.coin_alert_settings = lambda owner: {"webhook": ""}
        self.assertFalse(self.engine._notify_owner("x"))               # no webhook: nothing
        struct._current_user_id = Mock(side_effect=RuntimeError("no session"))
        self.assertFalse(self.engine._notify_owner("x"))               # never raises
        self.assertEqual(notifier.discord.call_count, 1)


class SessionOverCheckTests(_Base):
    def test_a_carried_order_past_its_session_is_not_cancelled(self):
        """12-05 re-review 5: nothing is left at the broker to cancel."""
        self._engine(_smx("0000040374", FLAT_PLACED, 4.7589, "SELL_FULL"),
                     rows=[_row(order_no="40374", order_price=4.71)])
        self.assertEqual(self.at(0), "session_over")
        self.assertEqual(self.at(40), "session_over")
        self.broker.get_current_price.assert_not_called()
        self.broker.get_overseas_order_history.assert_not_called()
        self.broker.cancel_overseas_order.assert_not_called()


class BrokerSyncMergeTests(_Base):
    """12-05 re-review 4: the balance sync stores its changes onto the state
    read again under the state lock."""

    def test_order_work_stored_while_the_sync_ran_survives_it(self):
        self._engine(_smx(), held=100)
        engine = self.engine
        engine._infinite_buy_symbols = lambda: {"SOXL"}
        load = engine._load_state_map
        writes = []

        def load_then_exit_watch_writes():
            snapshot = load()
            if not writes:
                writes.append(1)
                current = load()
                current["SMX.US"].update(pending_sell_order_no="0000036001", pending_sell_cancel_attempts=2)
                engine._save_state_map(current)
            return snapshot

        engine._load_state_map = load_then_exit_watch_writes
        engine._sync_broker_positions(market_filter="US")
        state = self.state()
        self.assertEqual(state["position_qty"], 100)                     # the sync's own change
        self.assertEqual((state["pending_sell_order_no"], state["pending_sell_cancel_attempts"]), ("0000036001", 2))

    def test_adoption_and_absent_positions_still_apply(self):
        others = {"OLD.US": dict(symbol="OLD", market="US", name="OLD", strategy_id="us_premarket",
                                 position_qty=5, avg_price=10.0, orders=[])}
        self._engine(_smx(), others=others)
        self.engine._infinite_buy_symbols = lambda: {"SOXL"}
        self.broker.get_balance.side_effect = lambda **_k: {"holdings": [
            {"symbol": "SMX", "qty": 159, "avg_price": 4.63, "name": "SMX"},
            {"symbol": "NEW", "qty": 7, "avg_price": 2.0, "name": "NEW"}]}
        self.engine._sync_broker_positions(market_filter="US")
        states = self.saved()
        self.assertEqual(states["NEW.US"]["position_qty"], 7)
        self.assertEqual(states["OLD.US"]["position_qty"], 0)
        self.assertEqual((states["SMX.US"]["position_qty"], states["SMX.US"]["pending_sell_order_no"]),
                         (159, "0000035699"))


if __name__ == "__main__":
    unittest.main()
