"""US day-trade page holdings (12-05 PAPER).

The dashboard listed SMX 159 (ledger + KIS balance) while /daytrade/us said
"보유 중인 미장 단타 종목이 없습니다": the page read only the day-trade ledger,
and the ledger read answers {} both for "nothing held" and for "could not
look" (PAPER admin check failed and cached for 60 s, or an unreadable file).
The page now merges the KIS balance, shows open orders and never turns a
failed read into an empty list.
"""
import datetime
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

API = Path(__file__).resolve().parents[1] / "src/app/page.daytrade.us/api.py"
# Process-wide holdings state (WIZ re-executes api.py on every request).
SHARED_KEY = "_stock8_us_holdings_view_v1"


class _Kst:
    @staticmethod
    def now():
        return datetime.datetime(2026, 12, 5, 2, 30, 0)


def _load_api():
    wiz = SimpleNamespace(model=lambda name: _Kst)
    scope = {"wiz": wiz, "__name__": "page_daytrade_us_api"}
    exec(compile(API.read_text(encoding="utf-8-sig"), str(API), "exec"), scope)
    return scope


def _reset_shared():
    sys.__dict__.pop(SHARED_KEY, None)


SMX_STATE = {
    "symbol": "SMX", "market": "US", "name": "SMX(시큐리티 매터스)", "strategy_id": "us_premarket",
    "position_qty": 159, "avg_price": 4.63, "last_price": 3.59,
    "pending_sell_order_no": "0000035699", "pending_sell_type": "SELL_STOP_LOSS",
    "pending_sell_qty": 159, "pending_sell_price": 4.0201, "pending_sell_placed_at": "2026-12-04 23:36:04",
}
SMX_ROW = {"symbol": "SMX", "market": "US", "name": "SMX(시큐리티 매터스)", "strategy_id": "us_premarket",
           "position_qty": 159, "avg_price": 4.63, "current_price": 3.59, "pnl": -165.36, "pnl_pct": -22.46,
           "source": "state_only"}
SMX_BROKER = {"symbol": "SMX", "name": "SMX", "qty": 159, "avg_price": 4.63, "current_price": 3.544,
              "eval_amount": 563.5, "profit_loss": -172.67}


class _Fs:
    def __init__(self, text):
        self.text_value = text
        self.read = SimpleNamespace(text=lambda path, default="": self.text_value)

    def exists(self, path):
        return self.text_value is not None


class _Broker:
    def __init__(self, holdings=None, error=None):
        self.holdings, self.error, self.calls = holdings, error, 0

    def get_balance(self):
        self.calls += 1
        if self.error:
            raise RuntimeError(self.error)
        return {"holdings": list(self.holdings or [])}


def _engine(state_map, ledger_rows=None, visible=True, file_text="{}", broker=None, reserved=()):
    rows = ledger_rows if ledger_rows is not None else [
        dict(SMX_ROW, symbol=s["symbol"], position_qty=s["position_qty"])
        for s in state_map.values() if int(s.get("position_qty", 0)) > 0]
    return SimpleNamespace(
        active_positions_from_state=lambda market_filter=None: list(rows),
        _load_state_map=lambda: dict(state_map),
        _daytrade_state_visible=lambda: visible,
        _state_path=lambda: "data/paper/daytrade/live_state.json",
        _fs=lambda: _Fs(file_text),
        _broker=lambda: broker or _Broker([]),
        _is_infinite_buy_symbol=lambda symbol, market="US": symbol == "SOXL" or symbol in reserved,
        _market_key=lambda market="", symbol="": "US" if (str(market).upper() == "US" or (not market and str(symbol).isalpha())) else "KS",
    )


class UsHoldingsViewTests(unittest.TestCase):
    def setUp(self):
        _reset_shared()
        self.addCleanup(_reset_shared)
        self.api = _load_api()

    def view(self, engine, verify_broker=False):
        return self.api["_us_positions_view"](engine, verify_broker=verify_broker)

    def test_ledger_and_broker_agree_with_open_stop_loss_shown(self):
        broker = _Broker([SMX_BROKER])
        result = self.view(_engine({"SMX.US": SMX_STATE}, broker=broker), verify_broker=True)
        (row,) = result["active_positions"]
        self.assertEqual((row["symbol"], row["position_qty"], row["ledger_qty"], row["broker_qty"]), ("SMX", 159, 159, 159))
        self.assertEqual(row["pending_sell_order_no"], "0000035699")
        self.assertIn("손절 매도 체결 대기 159주", row["status_label"])
        self.assertIn("12-04 23:36 접수", row["status_label"])
        self.assertTrue(result["positions_verified"])
        self.assertEqual(result["positions_source"], "ledger+broker")

    def test_hidden_ledger_shows_broker_holding_not_empty(self):
        """The 12-05 symptom: ledger hidden ({}), dashboard still had SMX from KIS."""
        broker = _Broker([SMX_BROKER])
        engine = _engine({}, ledger_rows=[], visible=False, broker=broker)
        result = self.view(engine)
        self.assertEqual([r["symbol"] for r in result["active_positions"]], ["SMX"])
        self.assertTrue(result["active_positions"][0]["broker_only"])
        self.assertEqual(broker.calls, 1)  # An empty ledger is always cross-checked.
        self.assertFalse(result["positions_verified"])
        self.assertIn("단타 장부 접근 확인", result["positions_message"])

    def test_unreadable_ledger_file_is_not_no_holdings(self):
        engine = _engine({}, ledger_rows=[], file_text='{"SMX.US": {"position_qty": 159', broker=_Broker(error="EGW00201"))
        result = self.view(engine)
        self.assertEqual(result["active_positions"], [])
        self.assertFalse(result["positions_verified"])
        self.assertIn("단타 장부 파일을 읽지 못했습니다", result["positions_message"])
        self.assertIn("보유 없음으로 판단하지 마세요", result["positions_message"])

    def test_both_reads_fail_keep_last_confirmed_list(self):
        self.view(_engine({"SMX.US": SMX_STATE}, broker=_Broker([SMX_BROKER])), verify_broker=True)
        self.api["_US_BROKER_HOLDINGS_CACHE"].clear()
        failed = _engine({}, ledger_rows=[], visible=False, broker=_Broker(error="timeout"))
        result = self.view(failed)
        (row,) = result["active_positions"]
        self.assertEqual((row["symbol"], row["stale"]), ("SMX", True))
        self.assertEqual(result["positions_source"], "last_good")
        self.assertFalse(result["positions_verified"])

    def test_truly_empty_is_verified(self):
        result = self.view(_engine({"SMX.US": dict(SMX_STATE, position_qty=0)}, ledger_rows=[], broker=_Broker([])))
        self.assertEqual(result["active_positions"], [])
        self.assertTrue(result["positions_verified"])

    def test_broker_holding_missing_from_ledger_is_listed(self):
        broker = _Broker([SMX_BROKER, dict(SMX_BROKER, symbol="ABC", name="ABC Corp", qty=10)])
        result = self.view(_engine({"SMX.US": SMX_STATE}, broker=broker), verify_broker=True)
        rows = {r["symbol"]: r for r in result["active_positions"]}
        self.assertEqual(set(rows), {"SMX", "ABC"})
        self.assertEqual((rows["ABC"]["position_qty"], rows["ABC"]["ledger_qty"]), (10, 0))
        self.assertIn("단타 장부에 수량 없음", rows["ABC"]["status_label"])

    def test_other_strategies_holdings_are_not_relabelled(self):
        broker = _Broker([dict(SMX_BROKER, symbol=s, qty=5) for s in ("SOXL", "QLD", "TQQQ")])
        result = self.view(_engine({}, ledger_rows=[], broker=broker, reserved=("QLD", "TQQQ")))
        self.assertEqual(result["active_positions"], [])
        self.assertTrue(result["positions_verified"])

    def test_ledger_row_absent_from_broker_stays_with_warning(self):
        result = self.view(_engine({"SMX.US": SMX_STATE}, broker=_Broker([])), verify_broker=True)
        (row,) = result["active_positions"]
        self.assertEqual((row["position_qty"], row["broker_qty"]), (159, 0))
        self.assertIn("KIS 잔고에 없음", row["status_label"])

    def test_quantity_mismatch_uses_broker_and_says_so(self):
        broker = _Broker([dict(SMX_BROKER, qty=100)])
        (row,) = self.view(_engine({"SMX.US": SMX_STATE}, broker=broker), verify_broker=True)["active_positions"]
        self.assertEqual(row["position_qty"], 100)
        self.assertIn("장부 159주 · KIS 100주", row["status_label"])

    def test_first_paint_skips_broker_when_ledger_has_rows(self):
        broker = _Broker([SMX_BROKER])
        result = self.view(_engine({"SMX.US": SMX_STATE}, broker=broker))
        self.assertEqual(broker.calls, 0)
        self.assertEqual([r["symbol"] for r in result["active_positions"]], ["SMX"])
        self.assertEqual(result["positions_source"], "ledger")

    def test_broker_balance_is_cached(self):
        broker = _Broker([SMX_BROKER])
        engine = _engine({"SMX.US": SMX_STATE}, broker=broker)
        self.view(engine, verify_broker=True)
        self.view(engine, verify_broker=True)
        self.assertEqual(broker.calls, 1)

    def test_caches_do_not_cross_broker_accounts(self):
        account_a = _engine({"SMX.US": SMX_STATE}, broker=_Broker([SMX_BROKER]))
        account_a.struct = SimpleNamespace(live_data_scope="account-a")
        self.view(account_a, verify_broker=True)
        broker_b = _Broker([])
        account_b = _engine({}, ledger_rows=[], visible=False, broker=broker_b)
        account_b.struct = SimpleNamespace(live_data_scope="account-b")
        result = self.view(account_b)
        self.assertEqual(broker_b.calls, 1)
        self.assertEqual(result["active_positions"], [])  # Not account A's SMX.

    def test_daily_log_keeps_us_carry_over_without_market_field(self):
        engine = _engine({})
        self.api["_engine"] = lambda: engine
        self.api["_load_daily_trade_summary"] = lambda **kw: {
            "logs": [{"symbol": "SMX", "market": "US", "action": "SELL", "pnl_net": 5},
                     {"symbol": "005930", "market": "KS", "action": "SELL", "pnl_net": 1}],
            "remaining_positions": [{"symbol": "SMX", "position_qty": 159}, {"symbol": "005930", "position_qty": 1}]}
        summary = self.api["_build_us_daily_payload"](target_date="20261204")["summary"]
        self.assertEqual([p["symbol"] for p in summary["remaining_positions"]], ["SMX"])
        self.assertEqual((summary["trade_count"], summary["wins"]), (1, 1))


class _BlockingBroker(_Broker):
    """get_balance() holds until released, like a slow KIS read."""

    def __init__(self, holdings):
        super().__init__(holdings)
        self.entered, self.release, self.lock = threading.Event(), threading.Event(), threading.Lock()

    def get_balance(self):
        with self.lock:
            self.calls += 1
        self.entered.set()
        self.release.wait(5)
        return {"holdings": list(self.holdings or [])}


class UsHoldingsAcrossRequestsTests(unittest.TestCase):
    """WIZ compiles api.py once but exec()s it into a fresh namespace on every
    request (season compiler.build), so module globals start empty each time.
    PR #72's 60 s balance cache, 30 min last confirmed list and single-flight
    sat in module globals and never worked in production: with the LIVE US
    ledger empty, every page request read the KIS overseas balance (three
    exchanges), sharing the KIS limit with domestic exit orders.

    Each call below execs api.py again, as a real request does."""

    def setUp(self):
        _reset_shared()
        self.addCleanup(_reset_shared)
        self.now = [1000.0]
        clock = mock.patch.object(time, "monotonic", lambda: self.now[0])
        clock.start()
        self.addCleanup(clock.stop)

    @staticmethod
    def request(engine, verify_broker=False):
        return _load_api()["_us_positions_view"](engine, verify_broker=verify_broker)

    def test_empty_ledger_reads_balance_once_per_ttl(self):
        broker = _Broker([])
        engine = _engine({}, ledger_rows=[], broker=broker)  # LIVE: nothing on the ledger
        for verify in (False, True, False, True, False):
            result = self.request(engine, verify_broker=verify)
            self.now[0] += 5
        self.assertEqual(broker.calls, 1)
        self.assertTrue(result["positions_verified"])
        self.now[0] += 60
        self.request(engine)
        self.assertEqual(broker.calls, 2)  # TTL over: read again.

    def test_last_confirmed_list_is_kept_across_requests(self):
        self.request(_engine({"SMX.US": SMX_STATE}, broker=_Broker([SMX_BROKER])), verify_broker=True)
        self.now[0] += 61  # balance cache expired, last confirmed list still fresh
        failed = _engine({}, ledger_rows=[], visible=False, broker=_Broker(error="timeout"))
        result = self.request(failed)
        (row,) = result["active_positions"]
        self.assertEqual((row["symbol"], row["stale"]), ("SMX", True))
        self.assertEqual(result["positions_source"], "last_good")
        self.assertFalse(result["positions_verified"])
        other = _engine({}, ledger_rows=[], visible=False, broker=_Broker(error="timeout"))
        other.struct = SimpleNamespace(live_data_scope="account-b")
        self.assertEqual(self.request(other)["active_positions"], [])  # Never another account's list.
        self.now[0] += 1800
        self.assertEqual(self.request(failed)["active_positions"], [])  # Older than 30 min.

    @staticmethod
    def failures():
        return sys.__dict__.get(SHARED_KEY, {}).get("broker_failures", {})

    def test_failed_read_is_not_retried_for_20_seconds(self):
        broker = _Broker(error="EGW00201")
        engine = _engine({}, ledger_rows=[], broker=broker)  # LIVE: nothing on the ledger
        first = self.request(engine)
        self.assertEqual(broker.calls, 1)
        self.assertIn("EGW00201", self.failures()["default"]["error"])
        for step, verify in ((5, True), (14, False)):  # 5 s, 19 s after the failure
            self.now[0] += step
            waiting = self.request(engine, verify_broker=verify)
            self.assertEqual(broker.calls, 1)
            self.assertEqual(waiting["active_positions"], [])
            self.assertFalse(waiting["positions_verified"])  # Never "no holdings".
            self.assertIn("조회 실패(잠시 뒤 재시도)", waiting["positions_message"])
            self.assertIn("보유 없음으로 판단하지 마세요", waiting["positions_message"])
        self.assertFalse(first["positions_verified"])
        self.now[0] += 2  # 21 s
        self.request(engine)
        self.assertEqual(broker.calls, 2)
        self.now[0] += 21
        broker.error, broker.holdings = None, []
        result = self.request(engine)
        self.assertEqual(broker.calls, 3)
        self.assertTrue(result["positions_verified"])
        self.assertNotIn("default", self.failures())  # Success clears the record.

    def test_waiting_after_failure_keeps_last_confirmed_list(self):
        self.request(_engine({"SMX.US": SMX_STATE}, broker=_Broker([SMX_BROKER])), verify_broker=True)
        self.now[0] += 61
        broker = _Broker(error="timeout")
        failed = _engine({}, ledger_rows=[], visible=False, broker=broker)
        for _ in range(2):
            result = self.request(failed)
            (row,) = result["active_positions"]
            self.assertEqual((row["symbol"], row["stale"]), ("SMX", True))
            self.assertEqual(result["positions_source"], "last_good")
            self.assertFalse(result["positions_verified"])
            self.now[0] += 5
        self.assertEqual(broker.calls, 1)

    def test_failure_wait_is_per_account(self):
        self.request(_engine({}, ledger_rows=[], broker=_Broker(error="timeout")))
        broker_b = _Broker([])
        account_b = _engine({}, ledger_rows=[], broker=broker_b)
        account_b.struct = SimpleNamespace(live_data_scope="account-b")
        self.assertTrue(self.request(account_b)["positions_verified"])
        self.assertEqual(broker_b.calls, 1)

    def test_concurrent_requests_share_one_balance_read(self):
        broker = _BlockingBroker([SMX_BROKER])
        engine = _engine({}, ledger_rows=[], broker=broker)
        results = {}

        def run(name):
            results[name] = self.request(engine)

        first = threading.Thread(target=run, args=("first",))
        first.start()
        self.assertTrue(broker.entered.wait(5))
        second = threading.Thread(target=run, args=("second",))
        second.start()
        second.join(0.3)
        self.assertTrue(second.is_alive())  # Waiting on the first request's read.
        broker.release.set()
        first.join(5)
        second.join(5)
        self.assertEqual(broker.calls, 1)
        for name in ("first", "second"):
            self.assertEqual([r["symbol"] for r in results[name]["active_positions"]], ["SMX"])


class UsHoldingsWiringTests(unittest.TestCase):
    def test_background_refresh_cross_checks_broker(self):
        import ast
        tree = ast.parse(API.read_text(encoding="utf-8-sig"))
        fn = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        calls = lambda name: [c for c in ast.walk(fn[name]) if isinstance(c, ast.Call)
                              and getattr(c.func, "id", "") == "_build_us_auto_status_payload"]
        snapshot = calls("_build_us_snapshot_payload")
        self.assertIn(["True"], [[ast.unparse(k.value) for k in c.keywords if k.arg == "verify_broker"] for c in snapshot])
        self.assertEqual([ast.unparse(k.value) for k in calls("us_get_auto_status")[0].keywords], ["True"])
        # Bootstrap lists the same holdings as the auto status it returns.
        boot = ast.unparse(fn["us_bootstrap"])
        self.assertNotIn("_us_managed_positions(engine)", boot)
        self.assertIn("auto_status.get('active_positions'", boot)



class UsTrendStatusFallbackTests(unittest.TestCase):
    """/us-trend before the worker's first snapshot listed no sleeves even
    when the ledger held QLD/SSO."""

    LEDGER = {"seed_usd": 20000, "equity": 20100, "peak_equity": 20100, "decisions": [], "equity_days": [],
              "signals": {"session": "2026-12-04", "by_index": {"QQQ": {"mom_pct": 12.5, "target_w": 0.8}}},
              "sleeves": {"QLD": {"index": "QQQ", "qty": 98, "cash": 200.0, "last_price": 100.0, "cost_usd": 9700.0,
                                  "pending": None, "alloc_usd": 10000.0, "target_w": 0.8, "realized_usd": 0,
                                  "trades": 1, "wins": 0, "last_session": "2026-12-04", "last_reason": "보유"},
                          "SSO": {"index": "SPY", "qty": 0, "cash": 10000.0, "last_price": 0.0, "cost_usd": 0.0,
                                  "pending": None, "alloc_usd": 10000.0}}}

    def _api(self, status_cache):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "us_trend_hold_for_page", API.parents[2] / "portal/trading/model/us_trend_hold.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.UsTrendHold.STATUS = status_cache
        ledger = self.LEDGER
        trading = SimpleNamespace(
            us_trend_hold_policy_read=lambda: {"enabled": True, "seed_usd": 20000, "updated_at": ""},
            us_trend_hold_worker_status=lambda: {}, us_trend_hold_ledger=lambda: ledger,
            db=lambda name: SimpleNamespace(rows=lambda **kw: []))

        class _Done(Exception):
            pass

        captured = {}

        def respond(code, **payload):
            captured.update(payload, code=code)
            raise _Done()

        wiz = SimpleNamespace(model=lambda name: SimpleNamespace(trading=trading) if name == "struct" else mod.UsTrendHold,
                              response=SimpleNamespace(status=respond))
        path = API.parents[1] / "page.ustrend/api.py"
        scope = {"wiz": wiz, "__name__": "page_ustrend_api"}
        exec(compile(path.read_text(encoding="utf-8-sig"), str(path), "exec"), scope)
        scope["_TRADING_MODE"] = "PAPER"
        return scope, captured, _Done, mod

    def test_ledger_fallback_lists_held_sleeves_like_the_worker(self):
        scope, captured, done, mod = self._api({})
        with self.assertRaises(done):
            scope["status"]()
        sleeves = {s["etf"]: s for s in captured["engine"]["sleeves"]}
        self.assertEqual((sleeves["QLD"]["qty"], sleeves["SSO"]["qty"]), (98, 0))
        worker = mod.UsTrendHold.snapshot(SimpleNamespace(state=self.LEDGER, policy={"enabled": True}))["sleeves"]
        for row in worker:
            mine = dict(sleeves[row["etf"]])
            self.assertTrue(mine.pop("from_ledger"))
            self.assertEqual(mine, row)

    def test_published_worker_snapshot_still_wins(self):
        scope, captured, done, _ = self._api({"sleeves": [{"etf": "QLD", "qty": 1}], "equity": 1})
        with self.assertRaises(done):
            scope["status"]()
        self.assertEqual(captured["engine"]["sleeves"], [{"etf": "QLD", "qty": 1}])


if __name__ == "__main__":
    unittest.main()
