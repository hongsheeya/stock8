"""Dashboard holdings split by owner (12-05).

The overview counted every broker holding except SOXL/TQQQ as 단타 보유:
PAPER trend-hold QLD/SSO and other infinite-buy cycle symbols were listed as
day trades, and a cycle symbol's unrealized P&L was added twice (cycle card +
day-trade summary). Each holding now has one owner, read from the ledgers
(cycles/watchlist, trend-hold policy/ledger, day-trade ledger); what none of
them books is shown as unclassified, and a failed read is reported as unknown
instead of "no holdings".

Order safety review (12-05): LIVE broker sync adopts personal holdings into
the day-trade ledger (000660 3주, 005930 13주, vrev, locked). A locked symbol
is never traded by the engine, so its ledger rows are listed as 편입·잠금,
outside the day-trade totals; SOXL is always infinite buy.
"""
import contextlib
import datetime
import unittest
from pathlib import Path
from types import SimpleNamespace

API = Path(__file__).resolve().parents[1] / "src/app/page.dashboard/api.py"
FX = 1400.0


class _Kst:
    @staticmethod
    def now():
        return datetime.datetime(2026, 12, 5, 12, 0, 0)

    @staticmethod
    def isoformat(with_offset=False):
        return "2026-12-05T12:00:00+09:00"


def _load_api():
    wiz = SimpleNamespace(model=lambda name: _Kst, logger=lambda *a: None)
    scope = {"wiz": wiz, "__name__": "page_dashboard_api"}
    exec(compile(API.read_text(encoding="utf-8-sig"), str(API), "exec"), scope)
    scope["_DASHBOARD_SHARED"] = {}  # no last-good reads carried between tests
    return scope


def _us(symbol, qty, avg, price):
    return {"symbol": symbol, "name": symbol, "qty": qty, "avg_price": avg, "current_price": price,
            "eval_amount": round(qty * price, 2), "profit_loss": round((price - avg) * qty, 2), "exchange": "NASD"}


def _ks(symbol, qty, avg, price, market="KS"):
    return {"symbol": symbol, "market": market, "name": f"종목{symbol}", "qty": qty, "avg_price": avg,
            "current_price": price, "purchase_amount": qty * avg, "eval_amount": qty * price,
            "profit_loss": (price - avg) * qty}


def _state(symbol, market, qty, avg, last, strategy="us_premarket"):
    return {"symbol": symbol, "market": market, "name": f"{symbol} 장부", "strategy_id": strategy,
            "position_qty": qty, "avg_price": avg, "last_price": last, "updated_at": "2026-12-05 10:00:00"}


class _Kis:
    def __init__(self, us=(), ks=(), us_error=None, ks_error=None, us_failures=None, fx=FX):
        self.us, self.ks = list(us), list(ks)
        self.fx = fx
        self.us_error, self.ks_error = us_error, ks_error
        # us_failures=N: only the first N overseas reads fail (cold PAPER cache).
        self.us_failures = us_failures
        self.calls = {"get_balance": 0, "get_domestic_balance": 0}
        self.timeouts = []
        self._timeout = None

    @contextlib.contextmanager
    def request_options(self, timeout=None, retries=None):
        previous, self._timeout = self._timeout, timeout
        try:
            yield
        finally:
            self._timeout = previous

    def get_present_balance(self):
        return {"usd_krw": self.fx, "withdrawable_krw": 1_000_000, "total_asset_krw": 0, "portfolio_eval_krw": 0,
                "meta": {"withdrawable_present": True, "withdrawable_key": "prvs_rcdl_excc_amt"}}

    def get_balance(self):
        self.calls["get_balance"] += 1
        self.timeouts.append(("get_balance", self._timeout))
        failing = self.calls["get_balance"] <= self.us_failures if self.us_failures is not None else bool(self.us_error)
        if failing:
            raise RuntimeError(self.us_error or "KIS 프로세스 간 호출 대기 한도 초과")
        return {"holdings": [dict(r) for r in self.us], "total_eval": sum(r["eval_amount"] for r in self.us),
                "cash_balance": 500.0}

    def get_domestic_balance(self):
        self.calls["get_domestic_balance"] += 1
        if self.ks_error:
            raise RuntimeError(self.ks_error)
        return {"holdings": [dict(r) for r in self.ks], "withdrawable_krw": 1_000_000,
                "portfolio_eval_krw": sum(r["eval_amount"] for r in self.ks), "total_asset_krw": 0, "raw": {}}

    def _get_usd_krw_rate_fallback(self):
        return {"rate": self.fx}


class _Fs:
    def __init__(self, text):
        self.text = text
        self.read = SimpleNamespace(text=lambda path, default="": self.text)

    def exists(self, path):
        return self.text is not None


class _DaytradeEngine:
    """The engine's ledger reads; with use_live_price it also merges every
    broker holding, as daytrade_engine.active_positions() does."""

    def __init__(self, state, kis, visible=True, file_text=None):
        self.state, self.kis, self.visible = state, kis, visible
        self.file_text = file_text
        self.calls = []

    def _rows(self):
        rows = {}
        for key, s in (self.state if self.visible else {}).items():
            if int(s.get("position_qty", 0)) > 0:
                rows[key] = {"symbol": s["symbol"], "market": s["market"], "name": s["name"],
                             "strategy_id": s["strategy_id"], "strategy_name": s["strategy_id"],
                             "position_qty": s["position_qty"], "avg_price": s["avg_price"],
                             "current_price": s["last_price"], "pnl": (s["last_price"] - s["avg_price"]) * s["position_qty"],
                             "pnl_pct": 0.0, "updated_at": s["updated_at"], "source": "state"}
        return rows

    def active_positions(self, sync_broker=True, use_live_price=True, market_filter=None):
        self.calls.append(("active_positions", sync_broker, use_live_price))
        rows = self._rows()
        if not use_live_price:
            return list(rows.values())
        broker = []
        try:
            broker += [dict(r, market=r.get("market", "KS")) for r in self.kis.get_domestic_balance()["holdings"]]
        except Exception:
            pass
        try:
            broker += [dict(r, market="US") for r in self.kis.get_balance()["holdings"]]
        except Exception:
            pass
        for item in broker:
            rows[f"{item['symbol']}.{item['market']}"] = {
                "symbol": item["symbol"], "market": item["market"], "name": item["name"], "strategy_id": "vrev",
                "strategy_name": "vrev", "position_qty": item["qty"], "avg_price": item["avg_price"],
                "current_price": item["current_price"], "eval_amount": item["eval_amount"],
                "cost_amount": item["avg_price"] * item["qty"], "pnl": item["profit_loss"], "pnl_pct": 0.0,
                "source": "broker"}
        return list(rows.values())

    def active_positions_from_state(self, market_filter=None):
        return list(self._rows().values())

    def _daytrade_state_visible(self):
        return self.visible

    def _load_state_map(self):
        return dict(self.state) if self.visible else {}

    def _state_path(self):
        return "data/paper/daytrade/live_state.json"

    def _fs(self):
        return _Fs(self.file_text if self.file_text is not None else ("{}" if not self.state else "{...}"))


class _Rows:
    def __init__(self, rows=(), error=None):
        self._rows, self.error = list(rows), error

    def rows(self, **kwargs):
        if self.error:
            raise RuntimeError(self.error)
        return list(self._rows)


class _Policy:
    """order_policy: read only. symbols as stored ({symbol: locked bool})."""

    def __init__(self, symbols=None, error=None):
        self.symbols, self.error = dict(symbols or {}), error
        self.reads = 0

    def read(self):
        self.reads += 1
        if self.error:
            raise RuntimeError(self.error)
        return {"infinite_buy": False, "daytrade": False, "daytrade_ks": False, "daytrade_us": False,
                "symbols": dict(self.symbols)}


def _trading(kis, engine, cycles=(), watchlist=(), trend=("QLD", "SSO"), trend_owner="admin",
             is_admin=True, cycles_error=None, policy=None):
    def get_active_cycles():
        if cycles_error:
            raise RuntimeError(cycles_error)
        return [dict(c) for c in cycles]
    return SimpleNamespace(
        broker_api=kis,
        kis_api=kis,
        daytrade_engine=engine,
        engine=SimpleNamespace(get_active_cycles=get_active_cycles, get_status=lambda: {"auto_trade": False}),
        db=lambda name: _Rows(watchlist if name == "etf_watchlist" else []),
        get_config=lambda key, default="": default,
        worker_status=lambda: {},
        us_trend_hold_reserved_symbols=lambda: set(trend),
        us_trend_hold_policy_read=lambda: {"enabled": True, "owner_user_id": trend_owner},
        _current_user_is_admin=lambda user_id=None: is_admin,
        order_policy=policy if policy is not None else _Policy(),
    )


def _cycle(symbol, qty, avg, price):
    return {"id": f"c-{symbol}", "symbol": symbol, "status": "ACTIVE", "total_qty": qty, "avg_price": avg,
            "current_price": price, "total_spent": qty * avg}


def _overview(api, trading, user="admin", paper=True, force_refresh=False):
    api.update({
        "_PAPER_MODE": paper,
        "_require_trading": lambda: trading,
        "_broker_setup_state": lambda *a, **k: {"allowed": True},
        "_firegate_overview_scope": lambda *a, **k: ({"enabled": False}, []),
        "_kis_connection_status": lambda *a, **k: {"success": True},
        "_dashboard_cache_scope": lambda: f"user:{user}",
        "_session_user_id": lambda: user,
        "_apply_live_us_prices_to_holdings": lambda trading, holdings, refresh=False: [dict(h) for h in holdings or []],
        "_attach_loc_buy_status": lambda trading, cycles, with_summary=False, live_refresh=True: (list(cycles), {"total": len(cycles)}),
        "_paper_account_issue": lambda trading: {},
        "_reconcile_broker_assets": lambda domestic, present: {"verified": False},
        "_safe_recent_logs": lambda trading, dump=20: [],
    })
    return api["_build_overview_payload"](force_refresh=force_refresh)


US_HELD = [_us("SMX", 159, 4.63, 3.59), _us("QLD", 10, 100.0, 110.0), _us("FNGU", 5, 300.0, 330.0),
           _us("SOXL", 20, 25.0, 30.0), _us("AAPL", 3, 200.0, 190.0)]
KS_HELD = [_ks("005930", 10, 70000, 72000), _ks("000660", 2, 150000, 160000)]
LEDGER = {"SMX.US": _state("SMX", "US", 159, 4.63, 3.59),
          "005930.KS": _state("005930", "KS", 10, 70000, 72000, strategy="vrev"),
          "TSLA.US": _state("TSLA", "US", 4, 250.0, 240.0)}
CYCLES = [_cycle("SOXL", 20, 25.0, 30.0), _cycle("FNGU", 5, 300.0, 330.0)]
WATCHLIST = [{"symbol": "SOXL"}, {"symbol": "FNGU"}]


def _symbols(rows):
    return sorted(r["symbol"] for r in rows)


class OverviewHoldingsSplitTests(unittest.TestCase):
    def setUp(self):
        self.api = _load_api()

    def build(self, us=US_HELD, ks=KS_HELD, ledger=LEDGER, cycles=CYCLES, watchlist=WATCHLIST, us_error=None,
              ks_error=None, visible=True, file_text=None, us_failures=None, fx=FX, **kwargs):
        self.kis = _Kis(us, ks, us_error=us_error, ks_error=ks_error, us_failures=us_failures, fx=fx)
        self.engine = _DaytradeEngine(ledger, self.kis, visible=visible, file_text=file_text)
        user = kwargs.pop("user", "admin")
        paper = kwargs.pop("paper", True)
        self.policy = kwargs.pop("policy", None) or _Policy()
        trading = _trading(self.kis, self.engine, cycles=cycles, watchlist=watchlist, policy=self.policy, **kwargs)
        return _overview(self.api, trading, user=user, paper=paper)

    def test_only_ledger_holdings_are_day_trades(self):
        """12-05: QLD (trend hold), FNGU (cycle) and manual shares were 단타 보유."""
        payload = self.build()
        self.assertEqual(_symbols(payload["daytrade_positions"]), ["005930", "SMX", "TSLA"])
        summary = payload["daytrade_position_summary"]
        self.assertEqual(summary["count"], 2)  # TSLA: in the ledger, not in the balance
        self.assertEqual(summary["unconfirmed_count"], 1)
        self.assertTrue(summary["verified"])
        tsla = next(r for r in payload["daytrade_positions"] if r["symbol"] == "TSLA")
        self.assertFalse(tsla["counted"])
        self.assertIn("KIS 잔고에 없음", tsla["note"])
        others = {r["symbol"]: r["owner"] for r in payload["other_holdings"]}
        self.assertEqual(others, {"QLD": "trend_hold", "AAPL": "unclassified", "000660": "unclassified"})
        groups = payload["holding_breakdown"]["groups"]
        self.assertEqual({k: g["count"] for k, g in groups.items()},
                         {"infinite_buy": 2, "trend_hold": 1, "daytrade": 2, "locked": 0, "unclassified": 2})

    def test_owner_totals_add_up_to_the_stock_value_once(self):
        payload = self.build()
        breakdown = payload["holding_breakdown"]
        owner_eval = sum(g["eval_amount_krw"] for g in breakdown["groups"].values())
        self.assertAlmostEqual(owner_eval, payload["portfolio_value"], delta=1)
        self.assertTrue(breakdown["reconciled"])
        self.assertTrue(breakdown["verified"])
        self.assertEqual(breakdown["message"], "")
        # A cycle symbol's P&L is no longer inside the day-trade P&L (the cycle
        # card already counts it): day trade = SMX + 005930 only.
        smx = (3.59 - 4.63) * 159 * FX
        samsung = (72000 - 70000) * 10
        self.assertAlmostEqual(payload["daytrade_position_summary"]["pnl_krw"], smx + samsung, delta=1)
        broker_pnl = sum(r["profit_loss"] * FX for r in US_HELD) + sum(r["profit_loss"] for r in KS_HELD)
        self.assertAlmostEqual(sum(g["pnl_krw"] for g in breakdown["groups"].values()), broker_pnl, delta=1)
        # Cycle card + day trades + other holdings = every holding once.
        cycle_pnl = sum((c["current_price"] - c["avg_price"]) * c["total_qty"] * FX for c in CYCLES)
        shown = cycle_pnl + payload["daytrade_position_summary"]["pnl_krw"] + payload["other_holdings_summary"]["pnl_krw"]
        self.assertAlmostEqual(shown, broker_pnl, delta=1)

    def test_overview_reads_each_balance_once(self):
        """The day-trade rows come from the balances already read; the old
        active_positions() call read both balances a second time."""
        self.build()
        self.assertEqual(self.kis.calls, {"get_balance": 1, "get_domestic_balance": 1})
        self.assertEqual(self.engine.calls, [("active_positions", False, False)])

    def test_watchlist_symbol_without_cycle_is_infinite_buy(self):
        payload = self.build(cycles=[_cycle("SOXL", 20, 25.0, 30.0)])
        fngu = next(r for r in payload["other_holdings"] if r["symbol"] == "FNGU")
        self.assertEqual(fngu["owner"], "infinite_buy")
        self.assertIn("진행 사이클 없음", fngu["note"])
        self.assertNotIn("FNGU", _symbols(payload["daytrade_positions"]))

    def test_watchlist_symbol_in_day_trade_ledger_stays_a_day_trade_and_is_flagged(self):
        ledger = dict(LEDGER, **{"FNGU.US": _state("FNGU", "US", 5, 300.0, 330.0)})
        payload = self.build(ledger=ledger, cycles=[_cycle("SOXL", 20, 25.0, 30.0)])
        fngu = next(r for r in payload["daytrade_positions"] if r["symbol"] == "FNGU")
        self.assertIn("무한매수 관심종목", fngu["note"])

    def test_cycle_symbol_left_in_the_day_trade_ledger_is_not_a_day_trade(self):
        ledger = dict(LEDGER, **{"FNGU.US": _state("FNGU", "US", 5, 300.0, 330.0)})
        payload = self.build(ledger=ledger)
        self.assertNotIn("FNGU", _symbols(payload["daytrade_positions"]))
        self.assertEqual(payload["holding_breakdown"]["groups"]["infinite_buy"]["count"], 2)

    def test_trend_hold_belongs_to_its_owner_only(self):
        payload = self.build(trend_owner="someone-else")
        qld = next(r for r in payload["other_holdings"] if r["symbol"] == "QLD")
        self.assertEqual(qld["owner"], "unclassified")

    def test_live_has_no_trend_hold(self):
        payload = self.build(paper=False)
        qld = next(r for r in payload["other_holdings"] if r["symbol"] == "QLD")
        self.assertEqual(qld["owner"], "unclassified")

    def test_short_read_failure_is_read_once_more_like_before(self):
        """PAPER: the overview's 2.6 s deadline misses three overseas calls
        behind the 1.1 s gateway on a cold cache. The old active_positions()
        read (broker defaults) warmed that cache; one 8 s read replaces it,
        only when the short read failed."""
        payload = self.build(us_failures=1)
        self.assertEqual(self.kis.timeouts, [("get_balance", 2.6), ("get_balance", 8.0)])
        self.assertEqual(self.kis.calls["get_domestic_balance"], 1)
        rows = {r["symbol"]: r for r in payload["daytrade_positions"]}
        self.assertEqual(rows["SMX"]["source"], "ledger+broker")
        self.assertEqual(rows["SMX"]["broker_qty"], 159)
        self.assertTrue(payload["daytrade_position_summary"]["verified"])
        self.assertEqual({r["symbol"]: r["owner"] for r in payload["other_holdings"]},
                         {"QLD": "trend_hold", "AAPL": "unclassified", "000660": "unclassified"})
        breakdown = payload["holding_breakdown"]
        self.assertEqual(breakdown["sources"]["US"], "second_read")
        self.assertFalse(breakdown["reconciled"])  # this build's totals lack the US value
        self.assertIn("미장 잔고 재조회값으로 분류", breakdown["message"])
        self.assertNotIn("차이", breakdown["message"])

    def test_failed_us_balance_is_unknown_not_empty(self):
        payload = self.build(us_error="EGW00201 초당 거래건수 초과")
        self.assertEqual(self.kis.calls["get_balance"], 2)  # short read + one second read
        rows = {r["symbol"]: r for r in payload["daytrade_positions"]}
        self.assertEqual(sorted(rows), ["005930", "SMX", "TSLA"])
        self.assertIn("KIS 잔고 조회 실패 · 장부 기준", rows["SMX"]["note"])
        self.assertTrue(rows["SMX"]["counted"])  # the ledger is the only answer left
        self.assertIsNone(rows["SMX"]["broker_qty"])
        summary = payload["daytrade_position_summary"]
        self.assertFalse(summary["verified"])
        self.assertIn("미장 잔고 조회 실패 · 장부 기준", summary["message"])
        breakdown = payload["holding_breakdown"]
        self.assertFalse(breakdown["verified"])
        self.assertEqual(breakdown["sources"]["US"], "unknown")
        self.assertIsNone(breakdown["gap_krw"])
        self.assertIn("미장 잔고 조회 실패 · 확인 불가", breakdown["message"])
        self.assertFalse(payload["other_holdings_summary"]["verified"])

    def test_hidden_ledger_for_an_admin_is_unknown_not_unclassified(self):
        """PAPER hides the ledger when the admin check failed (cached 60 s)."""
        payload = self.build(visible=False, is_admin=True)
        rows = {r["symbol"]: r for r in payload["daytrade_positions"]}
        self.assertEqual(sorted(rows), ["000660", "005930", "AAPL", "SMX"])
        self.assertFalse(rows["AAPL"]["owner_verified"])
        self.assertIn("단타 장부 확인 불가", rows["AAPL"]["note"])
        summary = payload["daytrade_position_summary"]
        self.assertFalse(summary["verified"])
        self.assertIn("보유 없음으로 판단하지 마세요", summary["message"])
        # Trend hold and cycles are read from their own ledgers.
        self.assertEqual(_symbols(payload["other_holdings"]), ["QLD"])
        self.assertEqual(payload["holding_breakdown"]["sources"]["ledger"], "unknown")

    def test_paper_member_without_day_trading_has_unclassified_holdings(self):
        payload = self.build(visible=False, is_admin=False, user="member", trend_owner="admin")
        self.assertEqual(payload["daytrade_positions"], [])
        self.assertTrue(payload["daytrade_position_summary"]["verified"])
        owners = {r["symbol"]: r["owner"] for r in payload["other_holdings"]}
        self.assertEqual(owners["AAPL"], "unclassified")
        self.assertEqual(owners["QLD"], "unclassified")
        self.assertTrue(payload["holding_breakdown"]["verified"])

    def test_unreadable_ledger_file_is_not_no_holdings(self):
        payload = self.build(ledger={}, file_text='{"SMX.US": {"position_qty": 159')
        self.assertFalse(payload["daytrade_position_summary"]["verified"])
        self.assertIn("단타 장부 파일을 읽지 못했습니다", payload["daytrade_position_summary"]["message"])
        smx = next(r for r in payload["daytrade_positions"] if r["symbol"] == "SMX")
        self.assertFalse(smx["owner_verified"])

    def test_live_locked_ledger_rows_are_not_day_trades(self):
        """LIVE broker sync adopted personal 000660 3주 / 005930 13주 into the
        ledger (vrev, no engine order). LIVE locks every symbol by default and
        the engine never trades a locked one: 편입·잠금, not 단타."""
        ks = [_ks("005930", 13, 70000, 72000), _ks("000660", 3, 150000, 160000)]
        ledger = {"SMX.US": _state("SMX", "US", 159, 4.63, 3.59),
                  "005930.KS": _state("005930", "KS", 13, 70000, 72000, strategy="vrev"),
                  "000660.KS": _state("000660", "KS", 3, 150000, 160000, strategy="vrev"),
                  "035720.KS": _state("035720", "KS", 4, 40000, 41000, strategy="vrev")}
        policy = _Policy({"SMX": False})  # only SMX was unlocked for day trading
        payload = self.build(ks=ks, ledger=ledger, policy=policy, paper=False)
        self.assertEqual(policy.reads, 1)  # read once per build, nothing written
        self.assertEqual(_symbols(payload["daytrade_positions"]), ["SMX"])
        summary = payload["daytrade_position_summary"]
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["locked_count"], 3)
        self.assertTrue(summary["verified"])
        self.assertAlmostEqual(summary["pnl_krw"], (3.59 - 4.63) * 159 * FX, delta=1)
        locked = {r["symbol"]: r for r in payload["other_holdings"] if r["owner"] == "locked"}
        self.assertEqual(sorted(locked), ["000660", "005930", "035720"])
        self.assertEqual(locked["000660"]["note"], "단타 장부 편입 3주 · 잠금(자동매매 제외)")
        self.assertEqual(locked["005930"]["note"], "단타 장부 편입 13주 · 잠금(자동매매 제외)")
        self.assertEqual(locked["005930"]["owner_label"], "편입·잠금")
        self.assertTrue(locked["005930"]["counted"])
        # Ledger only and not in the known balance: listed, not counted.
        self.assertFalse(locked["035720"]["counted"])
        self.assertIn("KIS 잔고에 없음", locked["035720"]["note"])
        breakdown = payload["holding_breakdown"]
        self.assertEqual(breakdown["groups"]["locked"]["count"], 2)
        self.assertAlmostEqual(breakdown["groups"]["locked"]["pnl_krw"], 2000 * 13 + 10000 * 3, delta=1)
        # Still every holding once: owners add up to the stock value.
        owner_eval = sum(g["eval_amount_krw"] for g in breakdown["groups"].values())
        self.assertAlmostEqual(owner_eval, payload["portfolio_value"], delta=1)
        self.assertTrue(breakdown["reconciled"])
        broker_pnl = sum(r["profit_loss"] * FX for r in US_HELD) + sum(r["profit_loss"] for r in ks)
        cycle_pnl = sum((c["current_price"] - c["avg_price"]) * c["total_qty"] * FX for c in CYCLES)
        shown = cycle_pnl + summary["pnl_krw"] + payload["other_holdings_summary"]["pnl_krw"]
        self.assertAlmostEqual(shown, broker_pnl, delta=1)

    def test_paper_locked_symbol_ledger_row_is_not_a_day_trade(self):
        payload = self.build(policy=_Policy({"005930": True}))
        self.assertEqual(_symbols(payload["daytrade_positions"]), ["SMX", "TSLA"])
        samsung = next(r for r in payload["other_holdings"] if r["symbol"] == "005930")
        self.assertEqual(samsung["owner"], "locked")
        self.assertEqual(payload["daytrade_position_summary"]["count"], 1)

    def test_unreadable_lock_state_keeps_day_trades_unverified_not_empty(self):
        payload = self.build(policy=_Policy(error="주문 권한 데이터 오류"), paper=False)
        rows = {r["symbol"]: r for r in payload["daytrade_positions"]}
        self.assertEqual(sorted(rows), ["005930", "SMX", "TSLA"])
        for row in rows.values():
            self.assertFalse(row["owner_verified"])
            self.assertIn("잠금 상태 확인 불가", row["note"])
        summary = payload["daytrade_position_summary"]
        self.assertEqual(summary["count"], 2)
        self.assertFalse(summary["verified"])
        self.assertIn("잠금 상태 확인 불가", summary["message"])
        breakdown = payload["holding_breakdown"]
        self.assertFalse(breakdown["verified"])
        self.assertEqual(breakdown["sources"]["locks"], "unknown")
        self.assertIn("종목 잠금 상태 조회 실패", breakdown["message"])

    def test_soxl_without_a_cycle_is_still_infinite_buy(self):
        """daytrade_engine reserves SOXL with or without a cycle."""
        payload = self.build(cycles=[], watchlist=[])
        soxl = next(r for r in payload["other_holdings"] if r["symbol"] == "SOXL")
        self.assertEqual(soxl["owner"], "infinite_buy")
        self.assertIn("진행 사이클 없음", soxl["note"])
        ledger = dict(LEDGER, **{"SOXL.US": _state("SOXL", "US", 20, 25.0, 30.0)})
        payload = self.build(ledger=ledger, cycles=[], watchlist=[])
        self.assertNotIn("SOXL", _symbols(payload["daytrade_positions"]))
        soxl = next(r for r in payload["other_holdings"] if r["symbol"] == "SOXL")
        self.assertEqual(soxl["owner"], "infinite_buy")
        self.assertIn("단타 장부에도 20주", soxl["note"])

    def test_day_trade_card_says_when_fx_is_unknown(self):
        payload = self.build(fx=0)
        summary = payload["daytrade_position_summary"]
        self.assertFalse(summary["verified"])
        self.assertIn("환율 확인 불가", summary["message"])

    def test_second_read_is_used_by_the_next_build(self):
        """LIVE has no GET cache to warm: the 8 s read is kept as the short
        read's last good value, so the next build's totals include it even
        when that build's short read fails again."""
        self.build(us_failures=1)
        store = self.api["_DASHBOARD_SHARED"]["kis_last_good"]
        self.assertIn(("user:admin", "get_balance", "()", "[]"), store)
        payload = self.build(us_error="KIS 프로세스 간 호출 대기 한도 초과")
        self.assertEqual(self.kis.calls["get_balance"], 1)  # no second read needed
        breakdown = payload["holding_breakdown"]
        self.assertEqual(breakdown["sources"]["US"], "stale")
        self.assertTrue(breakdown["reconciled"])
        us_eval = sum(r["eval_amount"] for r in US_HELD) * FX
        ks_eval = sum(r["eval_amount"] for r in KS_HELD)
        self.assertAlmostEqual(payload["portfolio_value"], us_eval + ks_eval, delta=2)
        smx = next(r for r in payload["daytrade_positions"] if r["symbol"] == "SMX")
        self.assertEqual(smx["broker_qty"], 159)

    def test_failed_cycle_read_leaves_ownership_unverified(self):
        payload = self.build(cycles_error="db locked", watchlist=[])
        breakdown = payload["holding_breakdown"]
        self.assertFalse(breakdown["verified"])
        self.assertIn("무한매수 사이클 조회 실패", breakdown["message"])
        fngu = next(r for r in payload["other_holdings"] if r["symbol"] == "FNGU")
        self.assertFalse(fngu["owner_verified"])


class LedgerReadTests(unittest.TestCase):
    def test_forced_refresh_sync_failure_falls_back_to_the_state(self):
        """A PAPER member's forced refresh: the engine's broker sync may not
        write the shared ledger and raises; the state read still answers."""
        api = _load_api()
        engine = _DaytradeEngine(LEDGER, _Kis())

        def refusing(sync_broker=True, use_live_price=True, market_filter=None):
            engine.calls.append(("active_positions", sync_broker, use_live_price))
            raise RuntimeError("단타 상태는 관리자만 변경할 수 있습니다.")
        engine.active_positions = refusing
        trading = SimpleNamespace(daytrade_engine=engine, _current_user_is_admin=lambda user_id=None: True)
        rows, error = api["_daytrade_ledger_rows"](trading, force_refresh=True)
        self.assertEqual(engine.calls, [("active_positions", True, False)])
        self.assertEqual(sorted(r["symbol"] for r in rows), ["005930", "SMX", "TSLA"])
        self.assertEqual(error, "")

    def test_empty_ledger_is_known_empty(self):
        api = _load_api()
        engine = _DaytradeEngine({}, _Kis(), file_text="")
        trading = SimpleNamespace(daytrade_engine=engine, _current_user_is_admin=lambda user_id=None: True)
        self.assertEqual(api["_daytrade_ledger_rows"](trading), ([], ""))


class HoldingMarketTests(unittest.TestCase):
    def test_markets(self):
        api = _load_api()
        market = api["_holding_market"]
        self.assertEqual(market("KQ", "247540"), "KS")
        self.assertEqual(market("NASD", "SMX"), "US")
        self.assertEqual(market("", "0001A0"), "KS")
        self.assertEqual(market("", "QLD"), "US")


if __name__ == "__main__":
    unittest.main()
