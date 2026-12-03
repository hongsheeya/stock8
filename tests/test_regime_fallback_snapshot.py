"""Direction trend: no index VWAP call on a fallback snapshot.

11-09 11:59, 11-27 13:05 and 12-01 12:37 PAPER sold 122630 with "지수 VWAP
회복 — 방향 추세 종료 청산 (지수 069500 +3.73% · VWAP 아래)" while the archived
069500 1-minute bars put the closed 5-minute bucket at 76,415 over a VWAP of
74,702 (+3.80%). 12-01 12:36:44 the runtime log kept the cause: "069500 라이브
분봉 fallback: 069500.KS의 분봉 데이터를 찾을 수 없습니다." When the minute
dataset fails, _latest_snapshot builds a one-bar session whose vwap is
max(previous close, open, state anchor, price now) and reuses it for up to
180 s, refreshing only the price. On an up day that vwap is the price at the
moment of the fallback, so the next small dip read as "VWAP 아래".

These tests build that fallback through the real _latest_snapshot with the
11-27 numbers and check that the trend rule no longer calls a trend or a
reversal on it, while the ETF's own stop-loss and the close flatten still run.
"""
import datetime
import sys
import unittest
from unittest.mock import Mock, patch

from test_daytrade_engine_regressions import _StrategyStub, _engine_with_state, daytrade_engine
from test_daytrade_p0_exit_fixes import _state, _watch_engine

STRATEGY = "paper_regime_trend"
_SNAP_KEY = "_trading_snapshot_cache_v3"
FALLBACK_AT = datetime.datetime(2026, 11, 27, 13, 3, 40)   # 069500 traded 76,480 (+3.89%)
EXIT_AT = datetime.datetime(2026, 11, 27, 13, 5, 25)       # 069500 at 76,366 (+3.73%)
INDEX_OPEN, INDEX_PREV_CLOSE = 73_620.0, 73_390.0
ETF_AVG = 47_411.0                                         # 122630 bought 10:15:35


def _quote(price, open_price):
    return {"price": price, "open": open_price, "high": price, "low": open_price,
            "prev_close": INDEX_PREV_CLOSE if open_price == INDEX_OPEN else 0, "source": "kis_domestic_quote"}


class _Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def _fallback_snapshots(first=76_480.0, second=76_366.0, symbol="069500", market="KS"):
    """The index snapshot as _latest_snapshot returned it at 13:03:40 (built)
    and 13:05:25 (reused from the cache with only the price refreshed).
    Defaults: 069500 on 11-27."""
    engine, _ = _engine_with_state({}, [])
    del engine._latest_snapshot
    clock = _Clock(FALLBACK_AT)
    engine._now = clock
    engine._append_runtime_log = lambda *a, **k: None
    engine._us_exchange = lambda _symbol: "NAS"
    prices = {symbol: first}
    broker = Mock()
    broker.get_domestic_current_price.side_effect = lambda code: _quote(prices[code], INDEX_OPEN)
    broker.get_current_price.side_effect = lambda code, exchange="": _quote(prices[code], INDEX_OPEN)
    engine._broker = lambda: broker
    prepare = Mock(side_effect=Exception(f"{symbol}.KS의 분봉 데이터를 찾을 수 없습니다."))
    with patch.object(sys, _SNAP_KEY, {}, create=True), \
            patch.object(type(engine.strategy), "prepare_live_dataset", prepare, create=True):
        built = engine._latest_snapshot(symbol, market=market)
        clock.now, prices[symbol] = EXIT_AT, second
        reused = engine._latest_snapshot(symbol, market=market)
    return built, reused, prepare


class RegimeFallbackSnapshotTests(unittest.TestCase):
    def setUp(self):
        for patcher in (patch.object(daytrade_engine, "_PAPER_MODE", True),
                        patch.object(_StrategyStub, "_default_profile_for_market", create=True,
                                     new=lambda self, **_k: {})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.built, self.reused, self.prepare = _fallback_snapshots()

    def _engine(self, now=EXIT_AT, state=None, etf_price=49_465.0, index=None, configs=None):
        engine, _ = _engine_with_state({"122630.KS": state} if state else {}, [], configs=configs)
        engine._now = lambda: now
        engine._append_runtime_log = lambda *a, **k: None
        etf = ({"date": "2026-11-27", "bars": [{"time": "13:04", "open": 49_400, "close": 49_450,
                                                 "vwap": 48_900, "bar_source": "kis_minute"}]},
               {"close": etf_price, "vwap": 48_900, "price_source": "kis_domestic_quote"})
        snaps = {"069500": index or self.reused, "122630": etf}
        engine._latest_snapshot = lambda symbol, market="KS": snaps[symbol]
        return engine

    def _signal(self, engine):
        return engine._signal_from_state("122630", market="KS", seed=5_000_000, strategy_id=STRATEGY,
                                         sync_broker=False)["signal"]

    # -- the mechanism, as it happened
    def test_the_fallback_vwap_is_the_price_when_it_was_built(self):
        (session, bar), (reused_session, reused_bar) = self.built, self.reused
        self.assertEqual(self.prepare.call_count, 1)        # the 13:05 call reused the 13:03 session
        self.assertTrue(session["fallback"])
        self.assertTrue(bar["intraday_unavailable"])
        self.assertEqual(bar["vwap"], 76_480.0)             # max(73,390 prev, 73,620 open, 76,480 now)
        self.assertIs(reused_session, session)
        self.assertEqual(reused_bar["close"], 76_366.0)     # price refreshed ...
        self.assertEqual(reused_bar["vwap"], 76_480.0)      # ... the "VWAP" not: 76,366 reads as below it

    # -- the fix
    def test_no_trend_or_reversal_call_on_a_fallback_index(self):
        view = self._engine()._regime_trend_view("122630")
        self.assertFalse(view["ok"])
        self.assertTrue(view["fallback"])
        self.assertFalse(view["reversed"])
        self.assertFalse(view["trend"])
        self.assertIn("VWAP 판정 보류", view["reason"])
        # The bar's own flag is enough (a session dict without "fallback").
        session, bar = self.reused
        view = self._engine(index=({"date": "2026-11-27", "bars": session["bars"]}, bar))._regime_trend_view("122630")
        self.assertTrue(view.get("fallback"))

    def test_the_vwap_exit_holds_but_the_stop_loss_still_fires(self):
        engine = self._engine()
        self.assertIsNone(engine._regime_trend_exit("122630", 49_465.0, ETF_AVG, market="KS"))
        stop = engine._regime_trend_exit("122630", 46_690.0, ETF_AVG, market="KS")  # below -1.5% (46,699.8)
        self.assertEqual(stop["action"], "SELL_STOP_LOSS")
        self.assertTrue(stop["risk_exit"])

    def test_auto_cycle_keeps_the_position_and_still_flattens_at_the_close(self):
        held = _state("122630", ETF_AVG, qty=34, strategy_id=STRATEGY, session_date="2026-11-27")
        signal = self._signal(self._engine(state=held))
        self.assertEqual(signal["action"], "HOLD")
        self.assertIn("VWAP 판정 보류", signal["reason"])
        closing = self._signal(self._engine(now=datetime.datetime(2026, 11, 27, 15, 12), state=held))
        self.assertEqual((closing["action"], closing["order_qty"]), ("SELL_FULL", 34))
        self.assertIn("장마감", closing["reason"])
        stopped = self._signal(self._engine(state=held, etf_price=46_690.0))
        self.assertEqual(stopped["action"], "SELL_STOP_LOSS")

    def test_no_new_entry_on_a_fallback_index(self):
        # Already a HOLD before (the fallback bar has no kis_minute source:
        # "실시간 분봉 지연"); now the view says why.
        signal = self._signal(self._engine(now=datetime.datetime(2026, 11, 27, 10, 20)))
        self.assertEqual(signal["action"], "HOLD")
        self.assertIn("VWAP 판정 보류", signal["reason"])

    # -- exit_mode "open" needs only the day open and the price
    OPEN_MODE = {"daytrade_regime_trend_exit_mode": "open"}

    def test_open_mode_still_exits_on_the_quote_when_the_index_is_back_below_its_open(self):
        _built, below_open, _prepare = _fallback_snapshots(first=73_700.0, second=73_500.0)
        self.assertEqual(below_open[1]["quote_open"], INDEX_OPEN)
        engine = self._engine(index=below_open, configs=self.OPEN_MODE)
        view = engine._regime_trend_view("122630")
        self.assertTrue(view["ok"] and view["reversed"] and view["stale"] and view["fallback"])
        self.assertFalse(view["trend"])
        exit_signal = engine._regime_trend_exit("122630", 49_000.0, ETF_AVG, market="KS")
        self.assertEqual(exit_signal["action"], "SELL_FULL")
        self.assertTrue(exit_signal["reason"].startswith("지수 시가 복귀"))
        # Up +3.73% from its open (11-27): keep holding.
        engine = self._engine(configs=self.OPEN_MODE)
        self.assertFalse(engine._regime_trend_view("122630")["reversed"])
        self.assertIsNone(engine._regime_trend_exit("122630", 49_465.0, ETF_AVG, market="KS"))

    def test_open_mode_holds_when_the_open_or_the_price_is_not_a_live_quote(self):
        session, bar = _fallback_snapshots(first=73_700.0, second=73_500.0)[1]
        for name, changed in (("stale quote", dict(bar, price_source="kis_quote_stale", quote_stale=True)),
                              ("state price", dict(bar, price_source="cached_state_fallback")),
                              ("no quote open", dict(bar, quote_open=0.0))):
            with self.subTest(name):
                engine = self._engine(index=(session, changed), configs=self.OPEN_MODE)
                view = engine._regime_trend_view("122630")
                self.assertFalse(view["ok"])
                self.assertIsNone(engine._regime_trend_exit("122630", 49_000.0, ETF_AVG, market="KS"))

    def test_open_mode_fallback_never_opens_a_position(self):
        engine = self._engine(now=datetime.datetime(2026, 11, 27, 10, 20), configs=self.OPEN_MODE)
        self.assertEqual(self._signal(engine)["action"], "HOLD")

    def test_us_fallback_is_not_a_view(self):
        # US fallback bars carry vwap 0: refused before this change as well.
        _built, (session, bar), _prepare = _fallback_snapshots(first=520.0, second=518.0, symbol="QQQ", market="US")
        self.assertTrue(session["fallback"])
        self.assertEqual(bar["vwap"], 0.0)
        engine = self._engine()
        engine._latest_snapshot = lambda symbol, market="KS": (session, bar)
        view = engine._regime_trend_view("QLD", market="US")
        self.assertFalse(view["ok"])
        self.assertFalse(view["reversed"])


class RegimeFallbackExitWatchTests(unittest.TestCase):
    """The 15-second exit watch (kr_execute_exit_watch) made the 11-27 sale."""

    def setUp(self):
        patcher = patch.object(daytrade_engine, "_PAPER_MODE", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        _built, self.reused, _prepare = _fallback_snapshots()

    def _run(self, index, etf_price=49_465.0, now=EXIT_AT, symbol="122630", avg=ETF_AVG):
        etf_bar = {"close": etf_price, "vwap": avg, "price_source": "kis_domestic_quote"}
        engine, _saved, _broker, decisions = _watch_engine(
            [_state(symbol, avg, qty=34, strategy_id=STRATEGY, session_date="2026-11-27")],
            {symbol: etf_price}, now=now)
        snaps = {"069500": index, symbol: ({}, etf_bar)}
        engine._latest_snapshot = lambda code, market="KS": snaps[code]
        engine.kr_execute_exit_watch(requested_seed=5_000_000)
        return decisions[symbol]

    @staticmethod
    def _real_index(source="kis_minute", price_source="kis_domestic_quote", **bar_extra):
        """069500 back under a real VWAP: closed 13:00-13:04 bucket 74,600 vs 74,702.
        Fetched at 13:05:10, after the bucket ended (_latest_snapshot stamps
        fetched_at; without it only a later bar closes a bucket, 12-02)."""
        rows = [{"time": "09:00", "open": INDEX_OPEN, "close": INDEX_OPEN, "vwap": INDEX_OPEN},
                {"time": "13:04", "open": 74_700, "close": 74_600, "vwap": 74_702}]
        if source:
            for row in rows:
                row["bar_source"] = source
        return ({"date": "2026-11-27", "bars": rows, "fetched_at": "2026-11-27 13:05:10"},
                {"close": 74_550, "vwap": 74_702, "price_source": price_source, **bar_extra})

    def test_a_real_index_bar_below_vwap_still_exits(self):
        decision = self._run(self._real_index())
        self.assertEqual(decision["action"], "SELL_FULL")
        self.assertIn("VWAP 아래", decision["reason"])

    def test_yahoo_bars_and_a_stale_quote_are_not_mistaken_for_a_fallback(self):
        # Yahoo bars (KIS minute fetch failed: no bar_source) carry a real,
        # if late, VWAP; exits may use them (10-21). A failed quote refresh
        # (_stale_bar) keeps the real session too.
        for name, index in (("yahoo bars", self._real_index(source="")),
                            ("stale quote", self._real_index(price_source="kis_quote_stale", quote_stale=True,
                                                             quote_stale_prev_source="kis_domestic_quote"))):
            with self.subTest(name):
                decision = self._run(index)
                self.assertEqual(decision["action"], "SELL_FULL")
                self.assertIn("VWAP 아래", decision["reason"])

    def test_bear_hold_on_a_fallback_index_waits_but_keeps_its_stop(self):
        # 069500 rallies back over its open and previous close while the
        # minute data is out: the fallback "VWAP" is the price when it was
        # built, so the next uptick used to read as a BEAR reversal.
        _built, rally, _prepare = _fallback_snapshots(first=73_700.0, second=73_760.0)
        self.assertGreater(rally[1]["close"], rally[1]["vwap"])
        decision = self._run(rally, symbol="114800", avg=1_300.0, etf_price=1_296.0)
        self.assertEqual(decision["action"], "HOLD")
        stopped = self._run(rally, symbol="114800", avg=1_300.0, etf_price=1_280.0)  # -1.54%
        self.assertEqual(stopped["action"], "SELL_STOP_LOSS")

    def test_the_fallback_index_no_longer_sells(self):
        decision = self._run(self.reused)
        self.assertEqual(decision["action"], "HOLD")

    def test_stop_and_close_flatten_still_run_on_a_fallback_index(self):
        self.assertEqual(self._run(self.reused, etf_price=46_690.0)["action"], "SELL_STOP_LOSS")
        closing = self._run(self.reused, now=datetime.datetime(2026, 11, 27, 15, 12))
        self.assertEqual(closing["action"], "SELL_FULL")
        self.assertIn("장마감", closing["reason"])


if __name__ == "__main__":
    unittest.main()
