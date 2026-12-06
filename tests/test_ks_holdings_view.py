"""KS day-trade page holdings (12-05).

/daytrade listed only the day-trade ledger, hid locked symbols (every
holding when the lock policy could not be read: analysis_allowed() answers
False then) and the manual refresh merged the overseas balance, so SMX and
SOXL sat on the KS list until the next poll. The page now merges the KIS
domestic balance, lists KS only, keeps locked holdings visible with a label,
shows open orders and never turns a failed read into an empty list. Orders
and exits keep using analysis_allowed() (the engine is not changed).
"""
import ast
import copy
import datetime
import json
import sys
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "src/app/page.daytrade/api.py"
ENGINE_CACHE_KEYS = ("_trading_kis_balance_cache_v2", "_trading_kis_balance_cache_ts")
# The page's own state between requests (WIZ re-runs api.py per request).
SHARED_KEY = "_stock8_ks_holdings_view_v1"


class _Kst:
    @staticmethod
    def now():
        return datetime.datetime(2026, 12, 5, 10, 30, 0)


class _Done(Exception):
    def __init__(self, code, payload):
        super().__init__(code)
        self.code, self.payload = code, payload


def _load_api(mode="PAPER"):
    params = {}

    def respond(code, **payload):
        raise _Done(code, payload)

    wiz = SimpleNamespace(model=lambda name: _Kst,
                          request=SimpleNamespace(query=lambda key, default=None: params.get(key, default)),
                          response=SimpleNamespace(status=respond))
    scope = {"wiz": wiz, "__name__": "page_daytrade_api"}
    exec(compile(API.read_text(encoding="utf-8-sig"), str(API), "exec"), scope)
    scope["_TRADING_MODE"] = mode
    scope["_require_daytrade_access"] = lambda: {}
    return scope, params


def _state(symbol, qty, avg, last, market="KS", name="", **extra):
    return {"symbol": symbol, "market": market, "name": name or symbol, "strategy_id": "vrev",
            "position_qty": qty, "avg_price": avg, "last_price": last, "updated_at": "2026-12-05 10:20:00",
            "first_buy_date": "20261205", **extra}


def _holding(symbol, qty, avg, price, name="", market="KS"):
    return {"symbol": symbol, "market": market, "name": name or symbol, "qty": qty, "avg_price": avg,
            "current_price": price, "purchase_amount": avg * qty, "eval_amount": price * qty,
            "profit_loss": (price - avg) * qty}


SAMSUNG = _state("005930", 10, 70000, 71000, name="삼성전자")
HYNIX = _state("000660", 3, 180000, 181000, name="SK하이닉스")
SMX_US = _state("SMX", 159, 4.63, 3.59, market="US", name="SMX")


class _Policy:
    def __init__(self, symbols=None, error=None):
        self.symbols, self.error = dict(symbols or {}), error

    def read(self):
        if self.error:
            raise RuntimeError(self.error)
        return {"daytrade_ks": True, "symbols": dict(self.symbols)}


class _Broker:
    def __init__(self, domestic=None, overseas=None, error=None):
        self.domestic, self.overseas, self.error = domestic, overseas, error
        self.calls = 0

    def get_domestic_balance(self):
        self.calls += 1
        if self.error:
            raise RuntimeError(self.error)
        return {"holdings": [dict(h) for h in (self.domestic or [])]}

    def get_balance(self):
        return {"holdings": [dict(h) for h in (self.overseas or [])]}

    def request_options(self, **kwargs):
        return nullcontext()


class _Fs:
    def __init__(self, text):
        self.text_value = text
        self.read = SimpleNamespace(text=lambda path, default="": self.text_value)

    def exists(self, path):
        return self.text_value is not None


class _Engine:
    """Stand-in with the engine's real rules for the parts the page reads."""

    def __init__(self, states, mode="PAPER", policy=None, broker=None, visible=True, file_text=None,
                 scope="acct-a", reserved=()):
        self.states = {f"{s['symbol']}.{s['market']}": copy.deepcopy(s) for s in states}
        self.paper = mode == "PAPER"
        self.struct = SimpleNamespace(live_data_scope=scope, order_policy=policy if policy is not None else _Policy())
        self.broker = broker or _Broker([])
        self.visible = visible
        self.file_text = json.dumps(self.states) if file_text is None else file_text
        self.reserved = set(reserved)
        self.sync_calls = []
        self.strategy = SimpleNamespace(symbol_name=lambda symbol: symbol)

    # ledger
    def _load_state_map(self):
        return copy.deepcopy(self.states) if self.visible else {}

    def active_positions_from_state(self, market_filter=None):
        rows = []
        for state in self._load_state_map().values():
            if int(state.get("position_qty", 0) or 0) <= 0:
                continue
            qty, avg, last = int(state["position_qty"]), float(state["avg_price"]), float(state["last_price"])
            rows.append({"symbol": state["symbol"], "market": state["market"], "name": state["name"],
                         "strategy_id": state["strategy_id"], "strategy_name": state["strategy_id"],
                         "first_buy_date": state.get("first_buy_date", ""), "opened_at": "",
                         "position_qty": qty, "avg_price": avg, "current_price": last,
                         "pnl": (last - avg) * qty, "pnl_pct": (last - avg) / avg * 100,
                         "updated_at": state.get("updated_at", ""), "source": "state_only"})
        return rows

    def _daytrade_state_visible(self):
        return self.visible

    def _state_path(self):
        return "data/paper/daytrade/live_state.json"

    def _fs(self):
        return _Fs(self.file_text)

    def _broker(self):
        return self.broker

    # ownership and locks (copied rules)
    def _is_infinite_buy_symbol(self, symbol, market="US"):
        symbol = str(symbol or "").strip().upper()
        return symbol == "SOXL" or (str(market or "").upper() == "US" and symbol in self.reserved)

    def _market_key(self, market="", symbol=""):
        hint = str(market or "").upper().strip()
        if hint in ("US", "NYSE", "NASD", "NASDAQ", "AMEX", "NYS"):
            return "US"
        if hint in ("KS", "KQ", "KR"):
            return "KS"
        sym = str(symbol or "").strip().upper()
        if sym.isdigit() and len(sym) == 6:
            return "KS"
        if sym and sym.replace(".", "").isalpha() and len(sym) <= 8:
            return "US"
        return "KS"

    def analysis_allowed(self, symbol):
        if self._is_infinite_buy_symbol(symbol, "US"):
            return False
        policy = self.struct.order_policy
        if policy is None:
            return self.paper
        try:
            return policy.read().get("symbols", {}).get(str(symbol).strip().upper(), not self.paper) is False
        except Exception:
            return False

    def active_positions(self, sync_broker=True, use_live_price=True, market_filter=None):
        """Old manual-refresh source: ledger plus every broker row, both markets."""
        self.sync_calls.append((sync_broker, use_live_price, market_filter))
        rows = {f"{r['symbol']}.{r['market']}": r for r in self.active_positions_from_state()}
        if use_live_price:
            for h in self.broker.domestic or []:
                rows[f"{h['symbol']}.KS"] = {**h, "position_qty": h["qty"], "source": "broker"}
            for h in self.broker.overseas or []:
                rows[f"{h['symbol']}.US"] = {**h, "market": "US", "position_qty": h["qty"], "source": "broker"}
        return list(rows.values())

    # live_status
    def _invalidate_kis_cache(self):
        pass

    def check_kis_connection(self):
        return {"connected": True}

    def shared_budget_status(self, requested_seed=0, use_cache_only=False, market="KS"):
        return {"budget_status": "ready", "source": "test", "total_seed_krw": 1000000, "effective_daytrade_seed": 1000000}

    def auto_enabled(self, market="KS"):
        return False

    def daily_loss_status(self, **kwargs):
        return {}

    def signal_status(self, symbol, **kwargs):
        return {"signal": {"action": "HOLD", "current_price": 0}, "state": {}, "profile": {}, "runtime": {}}


def _struct(engine, quotes=None):
    service = SimpleNamespace(
        defaults=lambda: {"symbol": "035420", "market": "KS", "strategy": "vrev", "seed": 5000000},
        latest_recommendation=lambda **kw: {"selected": {"symbol": "035420", "market": "KS", "name": "NAVER", "strategy_id": "vrev"}},
        symbol_name=lambda symbol: symbol, candidate_universe=lambda: [], strategy_options=lambda: [],
        strategy_spec=lambda strategy: {})
    kis = SimpleNamespace(get_domestic_current_price=lambda symbol: dict((quotes or {}).get(symbol, {})))
    trading = SimpleNamespace(daytrade_engine=engine, daytrade=service, kis_api=kis, worker_status=lambda: {},
                              get_config=lambda key, default=None: default)
    return SimpleNamespace(trading=trading)


class _EngineCacheIsolation(unittest.TestCase):
    """The engine's balance cache and the page's shared state live on sys;
    every test starts without other tests' copies."""

    @staticmethod
    def _owned(name):
        return name.startswith(ENGINE_CACHE_KEYS) or name == SHARED_KEY

    def setUp(self):
        self._saved = {}
        for name in list(vars(sys)):
            if self._owned(name):
                self._saved[name] = getattr(sys, name)
                delattr(sys, name)

    def tearDown(self):
        for name in list(vars(sys)):
            if self._owned(name):
                delattr(sys, name)
        for name, value in self._saved.items():
            setattr(sys, name, value)


class KsHoldingsEndpointTests(_EngineCacheIsolation):
    """Through the page endpoints: these fail on the code before the fix."""

    def call(self, name, engine, mode="PAPER", quotes=None, **query):
        api, params = _load_api(mode)
        api["_get_struct"] = lambda: _struct(engine, quotes)
        params.update(query)
        with self.assertRaises(_Done) as ctx:
            api[name]()
        self.assertEqual(ctx.exception.code, 200, ctx.exception.payload)
        return ctx.exception.payload

    def snapshot(self, engine, mode="PAPER", full=True):
        query = {"positions_detail": "full"} if full else {}
        return self.call("active_positions_snapshot", engine, mode=mode, market="KS", refresh_quotes="false", **query)

    def test_locked_holding_is_listed_with_lock_label(self):
        engine = _Engine([SAMSUNG, HYNIX], policy=_Policy({"005930": True}),
                         broker=_Broker([_holding("005930", 10, 70000, 71500), _holding("000660", 3, 180000, 181000)]))
        payload = self.snapshot(engine)
        rows = {r["symbol"]: r for r in payload["active_positions"]}
        self.assertEqual(set(rows), {"005930", "000660"})
        self.assertEqual(rows["005930"]["lock_state"], "locked")
        self.assertIn("자동매매 잠금", rows["005930"]["status_label"])
        self.assertEqual(rows["000660"]["lock_state"], "unlocked")
        self.assertNotIn("잠금", rows["000660"]["status_label"])

    def test_unreadable_lock_policy_keeps_every_holding(self):
        engine = _Engine([SAMSUNG, HYNIX], policy=_Policy(error="주문 권한 데이터 오류"),
                         broker=_Broker([_holding("005930", 10, 70000, 71500), _holding("000660", 3, 180000, 181000)]))
        self.assertFalse(engine.analysis_allowed("005930"))  # what hid the list
        payload = self.snapshot(engine)
        rows = payload["active_positions"]
        self.assertEqual(sorted(r["symbol"] for r in rows), ["000660", "005930"])
        for row in rows:
            self.assertEqual(row["lock_state"], "unknown")
            self.assertIn("잠금 상태 확인 불가", row["status_label"])
        self.assertIn("잠금 상태 확인 불가", payload["positions_message"])

    def test_live_unlisted_symbol_is_locked_like_the_order_path(self):
        engine = _Engine([SAMSUNG, HYNIX], mode="LIVE", policy=_Policy({"000660": False}),
                         broker=_Broker([_holding("005930", 10, 70000, 71500), _holding("000660", 3, 180000, 181000)]))
        rows = {r["symbol"]: r for r in self.snapshot(engine, mode="LIVE")["active_positions"]}
        self.assertEqual((rows["005930"]["lock_state"], rows["000660"]["lock_state"]), ("locked", "unlocked"))
        self.assertEqual(engine.analysis_allowed("005930"), False)
        self.assertEqual(engine.analysis_allowed("000660"), True)

    def test_poll_cross_checks_the_domestic_balance(self):
        broker = _Broker([_holding("005930", 12, 70000, 71500, name="삼성전자"),
                          _holding("035420", 5, 200000, 198000, name="NAVER")])
        payload = self.snapshot(_Engine([SAMSUNG], broker=broker))
        rows = {r["symbol"]: r for r in payload["active_positions"]}
        self.assertEqual(broker.calls, 1)
        self.assertEqual((rows["005930"]["position_qty"], rows["005930"]["ledger_qty"]), (12, 10))
        self.assertEqual(rows["005930"]["current_price"], 71500)
        self.assertIn("장부 10주 · KIS 12주", rows["005930"]["status_label"])
        self.assertEqual((rows["035420"]["position_qty"], rows["035420"]["ledger_qty"]), (5, 0))
        self.assertIn("단타 장부에 수량 없음", rows["035420"]["status_label"])
        self.assertTrue(payload["positions_verified"])
        self.assertEqual(payload["positions_source"], "ledger+broker")

    def test_manual_refresh_lists_only_ks_holdings(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)],
                         overseas=[{"symbol": "SMX", "qty": 159, "avg_price": 4.63, "current_price": 3.54},
                                   {"symbol": "SOXL", "qty": 40, "avg_price": 30.0, "current_price": 31.0}])
        engine = _Engine([SAMSUNG, SMX_US], broker=broker)
        payload = self.call("live_status", engine, symbol="005930", market="KS", strategy="vrev",
                            seed="1000000", force_refresh="true", positions_detail="full")
        self.assertEqual([r["symbol"] for r in payload["active_positions"]], ["005930"])
        self.assertTrue(payload["positions_verified"])
        # The refresh still runs the ledger sync it ran before (both markets),
        # without the display merge or per-row price reads.
        self.assertEqual(engine.sync_calls, [(True, False, None)])

    def test_regular_live_status_matches_the_poll(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)],
                         overseas=[{"symbol": "SMX", "qty": 159, "avg_price": 4.63, "current_price": 3.54}])
        engine = _Engine([SAMSUNG, SMX_US], policy=_Policy({"005930": True}), broker=broker)
        payload = self.call("live_status", engine, symbol="005930", market="KS", strategy="vrev",
                            seed="1000000", force_refresh="false", positions_detail="full")
        (row,) = payload["active_positions"]
        self.assertEqual((row["symbol"], row["lock_state"]), ("005930", "locked"))
        self.assertEqual(engine.sync_calls, [])
        # The screen before the rebuild never showed locked rows and sums all it gets.
        old = self.call("live_status", engine, symbol="005930", market="KS", strategy="vrev",
                        seed="1000000", force_refresh="false")
        self.assertEqual(old["active_positions"], [])
        self.assertIn("잠금 종목 1개", old["positions_message"])

    def test_failed_reads_are_not_reported_as_no_holdings(self):
        engine = _Engine([], visible=False, broker=_Broker(error="EGW00201"))
        payload = self.snapshot(engine)
        self.assertEqual(payload["active_positions"], [])
        self.assertFalse(payload["positions_verified"])
        self.assertIn("보유 없음으로 판단하지 마세요", payload["positions_message"])

    def test_open_orders_are_shown(self):
        stop = dict(SAMSUNG, pending_sell_order_no="0000012345", pending_sell_type="SELL_STOP_LOSS",
                    pending_sell_qty=10, pending_sell_price=68500, pending_sell_placed_at="2026-12-05 10:12:30")
        buy = _state("035420", 0, 0, 199000, name="NAVER", pending_buy_order_no="0000012399", pending_buy_qty=4,
                     pending_buy_price=199000, pending_buy_placed_at="2026-12-05 10:25:01")
        engine = _Engine([stop, buy], broker=_Broker([_holding("005930", 10, 70000, 68400)]))
        rows = {r["symbol"]: r for r in self.snapshot(engine)["active_positions"]}
        self.assertIn("손절 매도 체결 대기 10주", rows["005930"]["status_label"])
        self.assertIn("12-05 10:12 접수", rows["005930"]["status_label"])
        self.assertEqual(rows["005930"]["pending_sell_order_no"], "0000012345")
        self.assertEqual(rows["035420"]["position_qty"], 0)
        self.assertTrue(rows["035420"]["pending_only"])
        self.assertIn("매수 체결 대기 4주", rows["035420"]["status_label"])

    def _kpi_engine(self):
        """LIVE: a day-trade holding (000660), a ledger row adopted from the
        balance and locked (005930, at a loss, like the LIVE vrev rows), a
        private holding outside the ledger (locked by LIVE's default) and a
        buy waiting for its fill."""
        buy = _state("000270", 0, 0, 95000, name="기아", pending_buy_order_no="0000012400", pending_buy_qty=5,
                     pending_buy_placed_at="2026-12-05 10:25:01")
        broker = _Broker([_holding("005930", 10, 70000, 69000, name="삼성전자"),
                          _holding("000660", 3, 180000, 181000, name="SK하이닉스"),
                          _holding("035420", 20, 200000, 210000, name="NAVER")])
        return _Engine([SAMSUNG, HYNIX, buy], mode="LIVE", policy=_Policy({"005930": True, "000660": False}),
                       broker=broker)

    def test_pnl_card_counts_only_unlocked_ledger_rows(self):
        payload = self.snapshot(self._kpi_engine(), mode="LIVE")
        rows = {r["symbol"]: r for r in payload["active_positions"]}
        self.assertEqual(set(rows), {"005930", "000660", "035420", "000270"})  # all still listed
        self.assertEqual((rows["005930"]["in_ledger"], rows["005930"]["lock_state"]), (True, "locked"))
        self.assertIn("자동매매 잠금", rows["005930"]["status_label"])
        self.assertEqual((rows["000660"]["in_ledger"], rows["000660"]["lock_state"]), (True, "unlocked"))
        self.assertEqual((rows["035420"]["in_ledger"], rows["035420"]["broker_only"]), (False, True))
        self.assertEqual((rows["000270"]["in_ledger"], rows["000270"]["position_qty"]), (False, 0))
        summary = payload["positions_summary"]
        self.assertTrue(summary["kpi_available"])
        self.assertEqual((summary["held_count"], summary["kpi_count"], summary["locked_count"],
                          summary["outside_count"], summary["pending_only_count"]), (3, 1, 1, 1, 1))
        self.assertEqual((summary["kpi_pnl"], summary["kpi_eval_amount"]), (3000, 543000))
        self.assertEqual((summary["locked_pnl"], summary["locked_eval_amount"]), (-10000, 690000))
        self.assertEqual((summary["outside_pnl"], summary["outside_eval_amount"]), (200000, 4200000))
        locked_note = "잠금 종목 1개(평가손익 -₩10,000)는 단타 손익 합계에서 제외"
        outside_note = "장부 밖 국내 보유 1종목(평가 ₩4,200,000)은 단타 손익 합계에서 제외"
        for text in (payload["positions_message"], summary["kpi_note"]):
            self.assertIn(locked_note, text)
            self.assertIn(outside_note, text)
        self.assertEqual(payload["positions_detail"], "full")

    def test_screen_without_full_detail_gets_unlocked_ledger_rows_only(self):
        """The screen built before this change sums and counts every row."""
        payload = self.snapshot(self._kpi_engine(), mode="LIVE", full=False)
        self.assertEqual([r["symbol"] for r in payload["active_positions"]], ["000660"])
        self.assertEqual(payload["positions_detail"], "ledger")
        self.assertEqual((payload["positions_summary"]["outside_count"], payload["positions_summary"]["locked_count"]),
                         (1, 1))
        old_card = sum(r["pnl"] for r in payload["active_positions"])
        self.assertEqual((old_card, len(payload["active_positions"])), (3000, 1))

    def test_unreadable_lock_policy_leaves_the_card_unknown_not_zero(self):
        engine = _Engine([SAMSUNG, HYNIX], mode="LIVE", policy=_Policy(error="주문 권한 데이터 오류"),
                         broker=_Broker([_holding("005930", 10, 70000, 69000), _holding("000660", 3, 180000, 181000)]))
        payload = self.snapshot(engine, mode="LIVE")
        summary = payload["positions_summary"]
        self.assertFalse(summary["kpi_available"])
        self.assertEqual((summary["kpi_count"], summary["kpi_pnl"], summary["kpi_eval_amount"]), (None, None, None))
        self.assertEqual(summary["lock_unknown_count"], 2)
        self.assertIn("잠금 상태를 읽지 못해 단타 손익 합계는 확인 불가", payload["positions_message"])
        # The screen before the rebuild keeps the rows rather than going empty.
        old = self.snapshot(engine, mode="LIVE", full=False)
        self.assertEqual(sorted(r["symbol"] for r in old["active_positions"]), ["000660", "005930"])

    def test_screen_without_full_detail_keeps_balance_rows_when_ledger_is_unknown(self):
        engine = _Engine([], visible=False, broker=_Broker([_holding("005930", 10, 70000, 71500)]))
        payload = self.snapshot(engine, full=False)
        self.assertEqual([r["symbol"] for r in payload["active_positions"]], ["005930"])
        summary = payload["positions_summary"]
        self.assertFalse(summary["ledger_read"])
        self.assertFalse(summary["kpi_available"])
        self.assertIsNone(summary["kpi_pnl"])
        self.assertIn("단타 장부를 읽지 못해 단타 손익 합계는 확인 불가", payload["positions_message"])
        self.assertNotIn("장부 밖 국내 보유", payload["positions_message"])

    def test_live_status_cache_keeps_the_two_views_apart(self):
        engine = self._kpi_engine()
        api, params = _load_api("LIVE")
        api["_get_struct"] = lambda: _struct(engine)
        base = dict(symbol="005930", market="KS", strategy="vrev", seed="1000000", force_refresh="false")
        results = []
        for query in (dict(base, positions_detail="full"), dict(base)):
            params.clear()
            params.update(query)
            with self.assertRaises(_Done) as ctx:
                api["live_status"]()
            results.append(sorted(r["symbol"] for r in ctx.exception.payload["active_positions"]))
        self.assertEqual(results, [["000270", "000660", "005930", "035420"], ["000660"]])

    def test_bootstrap_lists_holdings_and_picks_an_unlocked_default(self):
        engine = _Engine([SAMSUNG, HYNIX], mode="LIVE", policy=_Policy({"000660": False}),
                         broker=_Broker([_holding("005930", 10, 70000, 71500), _holding("000660", 3, 180000, 181000)]))
        payload = self.call("bootstrap", engine, mode="LIVE", seed="1000000", positions_detail="full")
        self.assertEqual(sorted(r["symbol"] for r in payload["active_positions"]), ["000660", "005930"])
        self.assertEqual(payload["defaults"]["symbol"], "000660")
        self.assertIn("positions_verified", payload)


class KsHoldingsViewTests(_EngineCacheIsolation):
    def setUp(self):
        super().setUp()
        self.api, _ = _load_api("PAPER")

    def view(self, engine, **kwargs):
        return self.api["_ks_positions_view"](engine, **kwargs)

    def test_us_and_other_strategies_holdings_are_excluded(self):
        soxl = _state("SOXL", 40, 30.0, 31.0, market="US")
        qld = _state("QLD", 98, 100.0, 101.0, market="US")
        bad = _state("SOXL", 1, 30.0, 31.0, market="KS")  # mislabelled ledger row
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        rows = self.view(_Engine([SAMSUNG, SMX_US, soxl, qld, bad], broker=broker, reserved=("QLD",)),
                         verify_broker=True)["active_positions"]
        self.assertEqual([r["symbol"] for r in rows], ["005930"])

    def test_ledger_row_missing_from_balance_stays_with_warning(self):
        (row,) = self.view(_Engine([SAMSUNG], broker=_Broker([])), verify_broker=True)["active_positions"]
        self.assertEqual((row["position_qty"], row["broker_qty"]), (10, 0))
        self.assertIn("KIS 잔고에 없음", row["status_label"])

    def test_hidden_ledger_shows_broker_holdings(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        result = self.view(_Engine([], visible=False, broker=broker))
        self.assertEqual([r["symbol"] for r in result["active_positions"]], ["005930"])
        self.assertEqual(broker.calls, 1)  # An empty ledger is always cross-checked.
        self.assertFalse(result["positions_verified"])
        self.assertIn("단타 장부 접근 확인", result["positions_message"])

    def test_unreadable_ledger_file_is_not_no_holdings(self):
        engine = _Engine([], file_text='{"005930.KS": {"position_qty": 10', broker=_Broker(error="timeout"))
        result = self.view(engine)
        self.assertEqual(result["active_positions"], [])
        self.assertFalse(result["positions_verified"])
        self.assertIn("단타 장부 파일을 읽지 못했습니다", result["positions_message"])

    def test_both_reads_fail_keep_last_confirmed_list(self):
        self.view(_Engine([SAMSUNG], broker=_Broker([_holding("005930", 10, 70000, 71500)])), verify_broker=True)
        self.api["_KS_SHARED"]["broker"].clear()
        result = self.view(_Engine([], visible=False, broker=_Broker(error="timeout")))
        (row,) = result["active_positions"]
        self.assertEqual((row["symbol"], row["stale"]), ("005930", True))
        self.assertEqual(result["positions_source"], "last_good")
        self.assertFalse(result["positions_verified"])

    def test_truly_empty_is_verified(self):
        result = self.view(_Engine([dict(SAMSUNG, position_qty=0)], broker=_Broker([])))
        self.assertEqual(result["active_positions"], [])
        self.assertTrue(result["positions_verified"])

    def test_first_paint_skips_broker_when_ledger_has_rows(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        result = self.view(_Engine([SAMSUNG], broker=broker))
        self.assertEqual(broker.calls, 0)
        self.assertEqual(result["positions_source"], "ledger")

    def test_balance_is_cached_per_account(self):
        broker_a = _Broker([_holding("005930", 10, 70000, 71500)])
        engine_a = _Engine([SAMSUNG], broker=broker_a, scope="account-a")
        self.view(engine_a, verify_broker=True)
        self.view(engine_a, verify_broker=True)
        self.assertEqual(broker_a.calls, 1)
        broker_b = _Broker([])
        result = self.view(_Engine([], scope="account-b", broker=broker_b), verify_broker=True)
        self.assertEqual(broker_b.calls, 1)
        self.assertEqual(result["active_positions"], [])  # Not account A's 005930.

    def test_manual_refresh_rereads_the_balance(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        engine = _Engine([SAMSUNG], broker=broker)
        self.view(engine, verify_broker=True)
        self.view(engine, verify_broker=True, fresh=True)
        self.assertEqual(broker.calls, 2)

    def test_engine_balance_cache_saves_a_call(self):
        setattr(sys, "_trading_kis_balance_cache_v2", {"holdings_ok": True, "holdings": [_holding("005930", 10, 70000, 71500)]})
        setattr(sys, "_trading_kis_balance_cache_ts", time.time() - 5)
        broker = _Broker([])
        result = self.view(_Engine([SAMSUNG], broker=broker), verify_broker=True)
        self.assertEqual(broker.calls, 0)
        self.assertTrue(result["positions_verified"])
        setattr(sys, "_trading_kis_balance_cache_v2", {"holdings_ok": False, "holdings": []})
        self.api["_KS_SHARED"]["broker"].clear()
        self.view(_Engine([SAMSUNG], broker=broker), verify_broker=True)
        self.assertEqual(broker.calls, 1)  # A failed engine read is not "holds nothing".

    def test_live_engine_cache_is_per_account(self):
        api, _ = _load_api("LIVE")
        setattr(sys, "_trading_kis_balance_cache_v2:account-b", {"holdings_ok": True, "holdings": [_holding("000660", 3, 180000, 181000)]})
        setattr(sys, "_trading_kis_balance_cache_ts:account-b", time.time())
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        engine = _Engine([SAMSUNG], mode="LIVE", policy=_Policy({"005930": False}), broker=broker, scope="account-a")
        rows = api["_ks_positions_view"](engine, verify_broker=True)["active_positions"]
        self.assertEqual([r["symbol"] for r in rows], ["005930"])
        self.assertEqual(broker.calls, 1)

    def test_engine_balance_cache_is_never_written(self):
        """Its entry also carries the budget's cash fields."""
        engine_cache = {"holdings_ok": True, "holdings": [_holding("005930", 10, 70000, 71500)], "cash": 123}
        setattr(sys, "_trading_kis_balance_cache_v2", copy.deepcopy(engine_cache))
        setattr(sys, "_trading_kis_balance_cache_ts", time.time() - 5)
        self.view(_Engine([SAMSUNG], broker=_Broker([])), verify_broker=True)
        self.assertEqual(getattr(sys, "_trading_kis_balance_cache_v2"), engine_cache)
        for name in ENGINE_CACHE_KEYS:
            delattr(sys, name)
        self.api["_KS_SHARED"]["broker"].clear()
        self.view(_Engine([SAMSUNG], broker=_Broker([_holding("005930", 10, 70000, 71500)])), verify_broker=True)
        self.assertEqual([n for n in vars(sys) if n.startswith(ENGINE_CACHE_KEYS)], [])

    def test_quotes_refresh_only_unlocked_holdings(self):
        self.api["_get_struct"] = lambda: _struct(None, quotes={"005930": {"price": 72000}, "000660": {"price": 190000}})
        engine = _Engine([SAMSUNG, HYNIX], policy=_Policy({"000660": True}),
                         broker=_Broker([_holding("005930", 10, 70000, 71500), _holding("000660", 3, 180000, 181000)]))
        rows = {r["symbol"]: r for r in self.view(engine, verify_broker=True, refresh_quotes=True)["active_positions"]}
        self.assertEqual(rows["005930"]["current_price"], 72000)
        self.assertEqual(rows["005930"]["pnl"], 20000)
        self.assertEqual(rows["000660"]["current_price"], 181000)  # Locked: broker price, no extra quote call.


class KsHoldingsAcrossRequestsTests(_EngineCacheIsolation):
    """WIZ builds api.py into a fresh namespace on every request (app.api ->
    season compiler build), so state kept in module globals is gone by the
    next request. Each call here runs the file again, like production."""

    def call(self, engine, name="active_positions_snapshot", mode="PAPER", **query):
        api, params = _load_api(mode)
        api["_get_struct"] = lambda: _struct(engine)
        params.update(query or {"market": "KS", "refresh_quotes": "false", "positions_detail": "full"})
        with self.assertRaises(_Done) as ctx:
            api[name]()
        self.assertEqual(ctx.exception.code, 200, ctx.exception.payload)
        return api, ctx.exception.payload

    @staticmethod
    def age(seconds, *groups):
        """Push cached entries back in time, as if the requests came later."""
        shared = sys.__dict__[SHARED_KEY]
        for group in groups:
            for entry in shared[group].values():
                entry["ts"] -= seconds

    def test_one_balance_read_within_the_ttl(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        engine = _Engine([SAMSUNG], broker=broker)
        first, _ = self.call(engine)
        self.age(5, "view")  # past the 4 s view cache, inside the 60 s balance cache
        second, payload = self.call(engine)
        self.assertIsNot(first, second)  # two runs of the file
        self.assertIs(first["_KS_SHARED"], second["_KS_SHARED"])
        self.assertIs(first["_KS_SHARED"]["lock"], second["_KS_SHARED"]["lock"])
        self.assertEqual(broker.calls, 1)
        self.assertTrue(payload["positions_verified"])
        self.age(61, "broker", "view")
        self.call(engine)
        self.assertEqual(broker.calls, 2)

    def test_view_cache_spans_requests(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        engine = _Engine([SAMSUNG], broker=broker)
        self.call(engine)
        engine.states["005930.KS"]["position_qty"] = 7
        _, payload = self.call(engine)
        self.assertEqual(payload["active_positions"][0]["ledger_qty"], 10)  # within 4 s: the cached view

    def test_last_confirmed_list_survives_to_the_next_request(self):
        self.call(_Engine([SAMSUNG], broker=_Broker([_holding("005930", 10, 70000, 71500)])))
        self.age(61, "broker", "view")
        _, payload = self.call(_Engine([], visible=False, broker=_Broker(error="EGW00201")))
        (row,) = payload["active_positions"]
        self.assertEqual((row["symbol"], row["stale"]), ("005930", True))
        self.assertEqual(payload["positions_source"], "last_good")
        self.assertFalse(payload["positions_verified"])

    def test_a_ledger_change_rereads_the_cached_balance(self):
        """An exit empties the ledger row; the 60 s balance copy from before
        it must not bring the symbol back as a holding outside the ledger."""
        broker = _Broker([_holding("005930", 10, 70000, 71500)])
        engine = _Engine([SAMSUNG], broker=broker)
        self.call(engine)
        engine.states["005930.KS"]["position_qty"] = 0
        broker.domestic = []
        self.age(5, "view")
        _, payload = self.call(engine)
        self.assertEqual(broker.calls, 2)
        self.assertEqual(payload["active_positions"], [])
        self.assertTrue(payload["positions_verified"])

    def test_failed_read_waits_20_seconds_before_calling_kis_again(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)], error="EGW00201")
        engine = _Engine([SAMSUNG], broker=broker)
        _, first = self.call(engine)
        self.assertEqual(broker.calls, 1)
        self.assertIn("국내 잔고 조회 실패 (EGW00201)", first["positions_message"])
        self.age(5, "view")
        _, waiting = self.call(engine)
        self.assertEqual(broker.calls, 1)  # no KIS call within 20 s
        self.assertFalse(waiting["positions_verified"])
        self.assertIn("국내 잔고 조회 실패(잠시 뒤 재시도) · EGW00201", waiting["positions_message"])
        self.assertEqual([r["symbol"] for r in waiting["active_positions"]], ["005930"])  # ledger, not "none"
        # The manual refresh waits too.
        self.call(engine, name="live_status", symbol="005930", market="KS", strategy="vrev", seed="1000000",
                  force_refresh="true", positions_detail="full")
        self.assertEqual(broker.calls, 1)
        self.age(21, "broker_failures", "view")
        self.call(engine)
        self.assertEqual(broker.calls, 2)
        self.assertIn("acct-a", sys.__dict__[SHARED_KEY]["broker_failures"])  # failed again

    def test_success_clears_the_failure(self):
        broker = _Broker([_holding("005930", 10, 70000, 71500)], error="timeout")
        engine = _Engine([SAMSUNG], broker=broker)
        self.call(engine)
        self.age(21, "broker_failures", "view")
        broker.error = None
        _, payload = self.call(engine)
        self.assertEqual(broker.calls, 2)
        self.assertTrue(payload["positions_verified"])
        self.assertEqual(sys.__dict__[SHARED_KEY]["broker_failures"], {})

    def test_waiting_after_a_failure_keeps_the_last_confirmed_list(self):
        self.call(_Engine([SAMSUNG], broker=_Broker([_holding("005930", 10, 70000, 71500)])))
        self.age(61, "broker", "view")
        failing = _Broker(error="EGW00201")
        engine = _Engine([], visible=False, broker=failing)
        self.call(engine)
        self.age(5, "view")
        _, payload = self.call(engine)
        self.assertEqual(failing.calls, 1)
        (row,) = payload["active_positions"]
        self.assertEqual((row["symbol"], row["stale"]), ("005930", True))
        self.assertEqual(payload["positions_source"], "last_good")
        self.assertFalse(payload["positions_verified"])
        self.assertIn("잠시 뒤 재시도", payload["positions_message"])

    def test_a_failure_does_not_hold_back_another_account(self):
        failing = _Broker(error="EGW00201")
        self.call(_Engine([SAMSUNG], broker=failing, scope="account-a"))
        other = _Broker([_holding("000660", 3, 180000, 181000)])
        _, payload = self.call(_Engine([HYNIX], broker=other, scope="account-b"))
        self.assertEqual((failing.calls, other.calls), (1, 1))
        self.assertTrue(payload["positions_verified"])
        self.assertEqual(set(sys.__dict__[SHARED_KEY]["broker_failures"]), {"account-a"})

    def test_accounts_keep_separate_entries(self):
        broker_a = _Broker([_holding("005930", 10, 70000, 71500)])
        broker_b = _Broker([])
        self.call(_Engine([SAMSUNG], broker=broker_a, scope="account-a"))
        _, payload = self.call(_Engine([], broker=broker_b, scope="account-b"))
        self.assertEqual((broker_a.calls, broker_b.calls), (1, 1))
        self.assertEqual(payload["active_positions"], [])
        self.assertEqual(set(sys.__dict__[SHARED_KEY]["broker"]), {"account-a", "account-b"})


class KsHoldingsWiringTests(unittest.TestCase):
    def test_engine_order_path_is_untouched(self):
        """Display-only: the page no longer filters with analysis_allowed(),
        while the engine's order and exit paths still do."""
        page = ast.parse(API.read_text(encoding="utf-8-sig"))
        calls = [n for n in ast.walk(page) if isinstance(n, ast.Attribute) and n.attr == "analysis_allowed"]
        self.assertEqual(calls, [])
        engine =(ROOT / "src/portal/trading/model/struct/daytrade_engine.py").read_text(encoding="utf-8-sig")
        tree = ast.parse(engine)
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "analysis_allowed")
        self.assertIn("return False", ast.unparse(fn))
        self.assertIn("if self.analysis_allowed(p.get('symbol', ''))", engine)

    def test_view_shows_status_and_unverified_message(self):
        pug = (ROOT / "src/app/page.daytrade/view.pug").read_text(encoding="utf-8")
        ts = (ROOT / "src/app/page.daytrade/view.ts").read_text(encoding="utf-8")
        self.assertIn("item.status_label", pug)
        self.assertIn("positionsVerified === false", pug)
        self.assertIn("positions_verified", ts)
        self.assertIn("positions_message", ts)

    def test_view_asks_for_the_full_list_and_sums_ledger_rows(self):
        pug = (ROOT / "src/app/page.daytrade/view.pug").read_text(encoding="utf-8")
        ts = (ROOT / "src/app/page.daytrade/view.ts").read_text(encoding="utf-8")
        self.assertEqual(ts.count("positions_detail: 'full'"), 3)  # bootstrap, poll, live_status
        card = ts.split("private get ledgerPositions()", 1)[1].split("public get positionsValue()", 1)[0]
        self.assertIn("item.in_ledger === true", card)
        self.assertIn("item.lock_state === 'unlocked'", card)
        self.assertIn("this.ledgerPositions.reduce", card)
        self.assertIn("this.positionsSummary = data.positions_summary", ts)
        self.assertIn("kpi_available === false", ts)
        self.assertIn('div(*ngIf="!positionsKpiAvailable", class="dx-kpi-value is-muted") 확인 불가', pug)
        self.assertIn("span(class=\"dx-count\") {{heldPositionCount}}", pug)
        self.assertIn("{{ledgerPositionCount}}종목", pug)
        # The table and the empty state still follow the whole list (waiting orders included).
        self.assertIn('div(*ngIf="activePositionCount === 0", class="dx-empty")', pug)


class KsJournalMarketTests(unittest.TestCase):
    """The KS journal (period_trade_summary) listed SMX next to KRX names and
    added its USD P&L to the won total. market="KS" keeps KS rows only; the
    default (dashboard, US page) still covers every market."""

    @classmethod
    def setUpClass(cls):
        import builtins
        import importlib.util

        class _Strategy:
            def __init__(self, _struct):
                pass

            def symbol_name(self, symbol):
                return symbol

        wiz_stub = SimpleNamespace(model=lambda name: _Kst if name == "portal/trading/kst" else _Strategy)
        saved = getattr(builtins, "wiz", None)
        builtins.wiz = wiz_stub
        try:
            path = ROOT / "src/portal/trading/model/struct/daytrade_engine.py"
            spec = importlib.util.spec_from_file_location("daytrade_engine_ks_journal_test", path)
            cls.mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.mod)
        finally:
            if saved is None:
                delattr(builtins, "wiz")
            else:
                builtins.wiz = saved
        cls.strategy = _Strategy

    LOGS = [
        {"id": 1, "order_no": "K1", "symbol": "005930", "name": "삼성전자", "action": "BUY", "event_type": "DT_KS_BUY",
         "filled_price": 70000, "filled_qty": 10, "created": "2026-12-05 09:10:00", "message": ""},
        {"id": 2, "order_no": "K2", "symbol": "005930", "name": "삼성전자", "action": "SELL", "event_type": "DT_KS_SELL",
         "filled_price": 71000, "filled_qty": 4, "created": "2026-12-05 09:40:00", "message": ""},
        {"id": 3, "order_no": "U1", "symbol": "SMX", "name": "SMX", "action": "BUY", "event_type": "DT_US_BUY",
         "filled_price": 4.63, "filled_qty": 159, "created": "2026-12-05 09:50:00", "message": ""},
        {"id": 4, "order_no": "U2", "symbol": "SMX", "name": "SMX", "action": "SELL", "event_type": "DT_US_SELL",
         "filled_price": 4.80, "filled_qty": 59, "created": "2026-12-05 09:55:00", "message": ""},
    ]

    def engine(self):
        broker = SimpleNamespace(calls=[])
        broker.get_domestic_fills_by_date = lambda *a: broker.calls.append("domestic") or []
        broker.get_overseas_fills_by_date = lambda *a: broker.calls.append("overseas") or []
        broker.get_domestic_period_trade_profit = lambda *a: broker.calls.append("domestic_profit") or {}
        logs = [dict(row) for row in self.LOGS]
        struct = SimpleNamespace(db=lambda name: SimpleNamespace(rows=lambda **kw: [dict(r) for r in logs]),
                                 kis_api=broker, get_config=lambda key, default="": default)
        engine = self.mod.DomesticDaytradeEngine.__new__(self.mod.DomesticDaytradeEngine)
        engine.struct = struct
        engine._Daytrade = self.strategy
        engine._profile_for = lambda symbol, strategy_id="vrev", market="KS": {}
        engine._kr_sell_tax_exempt = lambda symbol="", name="": False
        engine._append_runtime_log = lambda *a, **kw: None
        engine._current_price = lambda symbol, market="KS", fallback=0.0: fallback
        return engine, broker

    def summary(self, **kwargs):
        engine, broker = self.engine()
        kwargs.setdefault("sync_broker", False)
        return engine.period_trade_summary(date_from="20261205", date_to="20261205", include_valuation=False, **kwargs), broker

    def test_ks_summary_leaves_us_rows_out(self):
        ks, _ = self.summary(market="KS")
        self.assertEqual({log["symbol"] for log in ks["logs"]}, {"005930"})
        self.assertEqual([(p["symbol"], p["position_qty"]) for p in ks["remaining_positions"]], [("005930", 6)])
        self.assertEqual((ks["remaining_position_count"], ks["remaining_qty_total"]), (1, 6))
        self.assertEqual({row["symbol"] for row in ks["symbol_summary"]}, {"005930"})
        self.assertEqual((ks["buy_count"], ks["sell_count"], ks["market_filter"]), (1, 1, "KS"))
        everything, _ = self.summary()
        ks_only = [log for log in everything["logs"] if log["symbol"] == "005930"]
        self.assertEqual(ks["pnl_net"], round(sum(log["pnl_net"] for log in ks_only)))

    def test_default_still_covers_every_market(self):
        everything, _ = self.summary()
        self.assertEqual({log["symbol"] for log in everything["logs"]}, {"005930", "SMX"})
        self.assertEqual({p["symbol"] for p in everything["remaining_positions"]}, {"005930", "SMX"})
        self.assertEqual(everything["market_filter"], "")
        us, _ = self.summary(market="US")
        self.assertEqual([p["symbol"] for p in us["remaining_positions"]], ["SMX"])

    def test_ks_summary_reads_only_domestic_history(self):
        _, broker = self.summary(market="KS", sync_broker=True)
        self.assertNotIn("overseas", broker.calls)
        self.assertIn("domestic", broker.calls)
        _, broker = self.summary(sync_broker=True)
        self.assertIn("overseas", broker.calls)

    def test_ks_page_journal_calls_pass_ks(self):
        def calls(path, fn_name):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == fn_name)
            return [c for c in ast.walk(fn) if isinstance(c, ast.Call)
                    and getattr(c.func, "attr", "") == "period_trade_summary"]
        for fn_name in ("daily_log", "period_summary"):
            (call,) = calls(API, fn_name)
            self.assertIn(("market", "'KS'"), [(k.arg, ast.unparse(k.value)) for k in call.keywords])
        # The US page keeps its own filter on the shared summary (PR #72).
        (us_call,) = calls(ROOT / "src/app/page.daytrade.us/api.py", "_load_daily_trade_summary")
        self.assertNotIn("market", [k.arg for k in us_call.keywords])


if __name__ == "__main__":
    unittest.main()
