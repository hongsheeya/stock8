"""Direction trend: a 5-minute index bucket is closed only once it is over.

12-02 (229200, KODEX 코스닥150, behind 233740):
- PAPER 10:10:32 on fresh bars: "지수 229200 +1.10% · VWAP 아래", sold 233740 at 4,940.
- LIVE 10:10:46: "지수 229200 +1.22% · VWAP 위", kept 233740 and stopped out
  at 10:12:07 (4,915).
The archived KIS 1-minute bars put the 10:05-10:09 bucket at 12,405 under a
VWAP of 12,408.93 (day open 12,270: +1.10%). LIVE's 12,420 (+1.22%) is inside
the 10:09 bar's range (12,400~12,435): its index session was fetched at
10:09:31 with the 10:09 bar still forming and reused (up to 180 s) at 10:10:46,
where "the bucket's last minute is in the data" took the half-built bar as the
bucket close.

Now a bucket is closed only when a later minute's bar exists or the bars were
fetched after the bucket ended, and an index dataset fetched before the newest
bucket ended is fetched again.
"""
import datetime
import sys
import unittest
from unittest.mock import Mock, patch

from test_daytrade_engine_regressions import _engine_with_state, daytrade_engine
from test_daytrade_p0_exit_fixes import _state, _watch_engine

DAY = "2026-12-02"
STRATEGY = "paper_regime_trend"
_SNAP_KEY = "_trading_snapshot_cache_v3"
DAY_OPEN = 12_270.0
ETF_AVG = 4_990.0           # LIVE 233740 bought 82 at 09:31:15
FORMING_AT = datetime.datetime(2026, 12, 2, 10, 9, 31)
LIVE_CHECK_AT = datetime.datetime(2026, 12, 2, 10, 10, 46)


def _bar(hhmm, close, vwap, **extra):
    return {"timestamp": f"{DAY} {hhmm}", "date": DAY, "time": hhmm, "open": close, "high": close,
            "low": close, "close": close, "vwap": vwap, "bar_source": "kis_minute", **extra}


def _index_bars(forming):
    """229200 from the 12-02 archive (cumulative close-weighted VWAP, as
    _decorate_bars computes it). forming=True: as fetched at 10:09:31."""
    rows = [_bar("09:00", 12_305.0, 12_305.0, open=DAY_OPEN),
            _bar("10:04", 12_440.0, 12_408.3153),
            _bar("10:05", 12_435.0, 12_408.5173),
            _bar("10:06", 12_430.0, 12_408.6342),
            _bar("10:07", 12_425.0, 12_408.8178),
            _bar("10:08", 12_435.0, 12_408.9505)]
    if forming:
        rows.append(_bar("10:09", 12_420.0, 12_409.05))       # half-built: above VWAP
    else:
        rows.append(_bar("10:09", 12_405.0, 12_408.9332))      # finished: under VWAP
        rows.append(_bar("10:10", 12_410.0, 12_408.94))        # the next minute, forming
    return rows


def _index_session(forming, fetched_at=None):
    session = {"date": DAY, "bars": _index_bars(forming)}
    if fetched_at:
        session["fetched_at"] = fetched_at
    return session


def _index_snap(forming, fetched_at):
    session = _index_session(forming, fetched_at)
    return session, {"close": session["bars"][-2]["close"], "vwap": session["bars"][-2]["vwap"],
                     "price_source": "kis_domestic_quote"}


def _etf_snap(price):
    return ({"date": DAY, "bars": [_bar("10:09", price, 4_960.0)]},
            {"close": price, "vwap": 4_960.0, "price_source": "kis_domestic_quote"})


class _Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class ClosedBucketRuleTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(daytrade_engine, "_PAPER_MODE", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine, _ = _engine_with_state({}, [])
        self.engine._now = lambda: LIVE_CHECK_AT

    def closed(self, forming, fetched_at=None):
        return self.engine._regime_closed_bar(_index_bars(forming), "KS", 5, fetched_at=fetched_at)

    def test_the_forming_last_minute_does_not_close_its_bucket(self):
        # 12-02 LIVE: fetched 10:09:31, judged 10:10:46.
        row = self.closed(forming=True, fetched_at=f"{DAY} 10:09:31")
        self.assertEqual(row["time"], "10:04")                  # the last bucket that was over
        self.assertEqual(self.closed(forming=True)["time"], "10:04")   # no fetch time: same

    def test_bars_fetched_after_the_bucket_end_close_it(self):
        finished = _index_bars(forming=False)[:-1]              # ends at 10:09, no 10:10 bar yet
        row = self.engine._regime_closed_bar(finished, "KS", 5, fetched_at=f"{DAY} 10:10:05")
        self.assertEqual((row["time"], row["close"]), ("10:09", 12_405.0))
        # Inside the settle margin (3 s) the previous bucket still stands.
        row = self.engine._regime_closed_bar(finished, "KS", 5, fetched_at=f"{DAY} 10:10:01")
        self.assertEqual(row["time"], "10:04")
        # A fetch time from another day says nothing.
        row = self.engine._regime_closed_bar(finished, "KS", 5, fetched_at="2026-12-01 15:30:00")
        self.assertEqual(row["time"], "10:04")

    def test_a_later_minute_closes_the_bucket_without_a_fetch_time(self):
        row = self.closed(forming=False)
        self.assertEqual((row["time"], row["close"]), ("10:09", 12_405.0))


class RegimeViewAtTheBoundaryTests(unittest.TestCase):
    """LIVE (the 12-02 case), with the index snapshot as _latest_snapshot returns it."""

    def setUp(self):
        patcher = patch.object(daytrade_engine, "_PAPER_MODE", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _engine(self, index, now=LIVE_CHECK_AT, etf_price=4_940.0):
        engine, _ = _engine_with_state({}, [])
        engine._now = lambda: now
        engine._append_runtime_log = lambda *a, **k: None
        snaps = {"229200": index, "233740": _etf_snap(etf_price)}
        engine._latest_snapshot = lambda symbol, market="KS": snaps[symbol]
        return engine

    def test_the_half_built_bar_no_longer_reads_above_vwap(self):
        engine = self._engine(_index_snap(forming=True, fetched_at=f"{DAY} 10:09:31"))
        view = engine._regime_trend_view("233740")
        self.assertNotIn("+1.22%", view["reason"])               # not the forming 12,420
        self.assertEqual(view["proxy_close"], 12_440.0)          # 10:00-10:04, the last bucket that was over
        self.assertFalse(view["reversed"])                       # no flip on a half-built bar
        self.assertIsNone(engine._regime_trend_exit("233740", 4_940.0, ETF_AVG, market="KS"))
        # Entries read the same bucket: the forming bar cannot open one either.
        self.assertTrue(view["trend"])
        self.assertEqual(view["reason"], "지수 229200 +1.39% · VWAP 위")

    def test_the_finished_bucket_exits(self):
        engine = self._engine(_index_snap(forming=False, fetched_at=f"{DAY} 10:10:32"))
        view = engine._regime_trend_view("233740")
        self.assertEqual(view["reason"], "지수 229200 +1.10% · VWAP 아래")   # PAPER's 10:10:32 call
        self.assertTrue(view["reversed"])
        self.assertFalse(view["trend"])
        exit_signal = engine._regime_trend_exit("233740", 4_940.0, ETF_AVG, market="KS")
        self.assertEqual(exit_signal["action"], "SELL_FULL")
        self.assertTrue(exit_signal["reason"].startswith("지수 VWAP 회복 — 방향 추세 종료 청산"))

    def test_the_stop_loss_does_not_wait_for_a_closed_bucket(self):
        engine = self._engine(_index_snap(forming=True, fetched_at=f"{DAY} 10:09:31"))
        stop = engine._regime_trend_exit("233740", 4_915.0, ETF_AVG, market="KS")   # -1.5%
        self.assertEqual(stop["action"], "SELL_STOP_LOSS")


class IndexRefetchTests(unittest.TestCase):
    """Through the real _latest_snapshot: the 10:09:31 dataset is not reused
    for the 10:05 bucket once that bucket is over."""

    def setUp(self):
        patcher = patch.object(daytrade_engine, "_PAPER_MODE", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        engine, _ = _engine_with_state({}, [])
        del engine._latest_snapshot
        self.clock = _Clock(FORMING_AT)
        engine._now = self.clock
        engine._append_runtime_log = lambda *a, **k: None
        broker = Mock()
        broker.get_domestic_current_price.side_effect = lambda code: {
            "price": 12_420.0 if self.clock.now < datetime.datetime(2026, 12, 2, 10, 10) else 12_400.0,
            "open": DAY_OPEN, "high": 12_450.0, "low": DAY_OPEN, "prev_close": 12_150.0,
            "source": "kis_domestic_quote"}
        engine._broker = lambda: broker
        self.engine = engine
        self.fail_fetch = False

        def prepare(symbol, market="KS", period="5d", interval="1m"):
            if self.fail_fetch:
                raise Exception(f"{symbol}.KS의 분봉 데이터를 찾을 수 없습니다.")
            return [_index_session(forming=self.clock.now < datetime.datetime(2026, 12, 2, 10, 10))]

        self.prepare = Mock(side_effect=prepare)
        for patcher in (patch.object(sys, _SNAP_KEY, {}, create=True),
                        patch.object(type(engine.strategy), "prepare_live_dataset", self.prepare, create=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def view_at(self, *hms):
        self.clock.now = datetime.datetime(2026, 12, 2, *hms)
        return self.engine._regime_trend_view("233740")

    def test_the_index_is_fetched_again_once_its_bucket_is_over(self):
        view = self.view_at(10, 9, 31)
        self.assertEqual(self.prepare.call_count, 1)
        self.assertEqual(view["proxy_close"], 12_440.0)
        self.assertEqual(getattr(sys, _SNAP_KEY)["229200.KS"]["session"]["fetched_at"], f"{DAY} 10:09:31")
        self.view_at(10, 9, 50)                                 # same bucket: reused
        self.assertEqual(self.prepare.call_count, 1)
        view = self.view_at(10, 10, 46)                         # 12-02 LIVE's check
        self.assertEqual(self.prepare.call_count, 2)
        self.assertEqual(view["reason"], "지수 229200 +1.10% · VWAP 아래")
        self.assertTrue(view["reversed"])
        exit_signal = self.engine._regime_trend_exit("233740", 4_940.0, ETF_AVG, market="KS", view=view)
        self.assertEqual(exit_signal["action"], "SELL_FULL")
        self.view_at(10, 12, 7)                                 # once per bucket
        self.assertEqual(self.prepare.call_count, 2)

    def test_no_refetch_inside_the_settle_margin(self):
        self.view_at(10, 9, 31)
        view = self.view_at(10, 10, 1)
        self.assertEqual(self.prepare.call_count, 1)
        self.assertEqual(view["proxy_close"], 12_440.0)         # still the 10:00 bucket, no flip
        self.assertFalse(view["reversed"])

    def test_a_failed_refetch_falls_back_without_a_vwap_call(self):
        # PR #62 stays: no minute data -> no trend and no VWAP reversal.
        self.view_at(10, 9, 31)
        self.fail_fetch = True
        view = self.view_at(10, 10, 46)
        self.assertEqual(self.prepare.call_count, 2)
        self.assertTrue(view.get("fallback"))
        self.assertFalse(view["reversed"])
        self.assertIn("VWAP 판정 보류", view["reason"])

    def test_us_views_never_drop_the_cache(self):
        cache = getattr(sys, _SNAP_KEY)
        cache["QQQ.US"] = {"session": {}, "bar": {}, "ts": FORMING_AT, "dataset_ts": FORMING_AT}
        self.clock.now = LIVE_CHECK_AT
        self.assertFalse(self.engine._expire_index_bars_before_bucket("QQQ", "US", 5))
        self.assertIn("QQQ.US", cache)


class ExitWatchAtTheBoundaryTests(unittest.TestCase):
    """The 15-second exit watch (kr_execute_exit_watch) held 233740 on 12-02."""

    def _run(self, index, etf_price=4_940.0, paper=False):
        with patch.object(daytrade_engine, "_PAPER_MODE", paper):
            # The engine's own 09:31:15 fill: LIVE watches only positions with
            # engine order evidence (12-05 order-safety review).
            bought = [{"timestamp": f"{DAY} 09:31:15", "action": "BUY1", "qty": 82, "price": ETF_AVG,
                       "status": "FILLED", "filled_qty": 82, "filled_price": ETF_AVG, "order_no": "0000012345"}]
            engine, _saved, _broker, decisions = _watch_engine(
                [_state("233740", ETF_AVG, qty=82, strategy_id=STRATEGY, session_date=DAY, orders=bought)],
                {"233740": etf_price}, now=LIVE_CHECK_AT)
            engine.struct.live_data_scope = "scope"
            if not paper:
                engine.analysis_allowed = lambda _symbol: True   # the stub has no LIVE lock policy
            snaps = {"229200": index, "233740": _etf_snap(etf_price)}
            engine._latest_snapshot = lambda code, market="KS": snaps[code]
            engine.kr_execute_exit_watch(requested_seed=5_000_000)
        return decisions["233740"]

    def test_forming_bar_holds_and_the_finished_bucket_sells(self):
        for paper in (False, True):
            with self.subTest(paper=paper):
                held = self._run(_index_snap(forming=True, fetched_at=f"{DAY} 10:09:31"), paper=paper)
                self.assertEqual(held["action"], "HOLD")
                sold = self._run(_index_snap(forming=False, fetched_at=f"{DAY} 10:10:32"), paper=paper)
                self.assertEqual(sold["action"], "SELL_FULL")
                self.assertIn("지수 229200 +1.10% · VWAP 아래", sold["reason"])

    def test_the_stop_loss_still_fires_on_a_forming_bar(self):
        stopped = self._run(_index_snap(forming=True, fetched_at=f"{DAY} 10:09:31"), etf_price=4_915.0)
        self.assertEqual(stopped["action"], "SELL_STOP_LOSS")


if __name__ == "__main__":
    unittest.main()
