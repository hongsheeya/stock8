"""12-07 worker watchdog: revive only ended threads whose switch is ON, alert
once per incident, never double a live loop, keep the worker loop running
when its own error handler fails. Fakes only: no broker, no server, no data/."""
import ast
import datetime
import importlib.util
import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import flask

ROOT = Path(__file__).resolve().parents[1]
STRUCT = ROOT / "src/portal/trading/model/struct.py"
spec = importlib.util.spec_from_file_location("worker_watchdog", ROOT / "src/portal/trading/model/worker_watchdog.py")
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)


def struct_methods(*names):
    tree = ast.parse(STRUCT.read_text(encoding="utf-8-sig"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Struct")
    found = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert sorted(n.name for n in found) == sorted(names), names
    return found


def module_env(env):
    """Run struct.py's process-wide lock and switch lines in env, the way each
    wiz.model() execution of the module does."""
    tree = ast.parse(STRUCT.read_text(encoding="utf-8-sig"))
    nodes = [n for n in tree.body
             if (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_STRUCT_WORKER_LOCK" for t in n.targets))
             or (isinstance(n, ast.FunctionDef) and n.name == "_worker_watchdog_enabled")]
    assert len(nodes) == 2
    env.setdefault("_os", os)
    env.setdefault("threading", threading)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(STRUCT), "exec"), env)
    return env


class SlowDeadThread:
    """An ended thread whose is_alive() is slow, to widen a start race."""

    def is_alive(self):
        threading.Event().wait(0.2)
        return False


def exec_methods(names, env):
    exec(compile(ast.Module(body=struct_methods(*names), type_ignores=[]), str(STRUCT), "exec"), env)
    return env


class FakeThread:
    def __init__(self, alive=True):
        self.alive = alive

    def is_alive(self):
        return self.alive


class Recorder:
    def __init__(self):
        self.sent = []

    def __call__(self, owners, text, kind, key):
        self.sent.append((kind, key, tuple(owners)))

    def kinds(self):
        return [kind for kind, _key, _owners in self.sent]


def probe(**kw):
    base = {"key": "paper_worker:admin", "label": "모의 매매 워커", "owners": ["admin"], "enabled": True,
            "started": True, "alive": True, "heartbeat_ts": 1000.0, "stale_after_sec": 600, "revive": None}
    base.update(kw)
    return base


class WatchdogDecisionTests(unittest.TestCase):
    def setUp(self):
        self.sent = Recorder()
        self.dog = wd.Watchdog(notify=self.sent)

    def test_dead_thread_is_revived_and_success_is_alerted_once(self):
        calls = []
        revive = lambda: calls.append(1) or True
        self.dog.check([probe(alive=False, revive=revive)], 2000.0)
        self.assertEqual((calls, self.sent.kinds()), ([1], [wd.DEAD]))
        # The new thread has not stamped a heartbeat yet: wait, no second revive.
        self.dog.check([probe(alive=True, heartbeat_ts=1000.0, revive=revive)], 2060.0)
        self.assertEqual((calls, self.sent.kinds()), ([1], [wd.DEAD]))
        self.dog.check([probe(alive=True, heartbeat_ts=2100.0, revive=revive)], 2120.0)
        for now in (2180.0, 2240.0):
            self.dog.check([probe(alive=True, heartbeat_ts=now - 5, revive=revive)], now)
        self.assertEqual((calls, self.sent.kinds()), ([1], [wd.DEAD, wd.REVIVED]))
        self.assertEqual(self.dog.incidents, {})

    def test_off_never_revives_or_alerts(self):
        revive = mock.Mock(return_value=True)
        for now in (2000.0, 2060.0, 9000.0):
            self.dog.check([probe(alive=False, enabled=False, revive=revive)], now)
        revive.assert_not_called()
        self.assertEqual(self.sent.sent, [])

    def test_switch_turned_off_during_an_incident_ends_it_silently(self):
        revive = mock.Mock(side_effect=RuntimeError("boom"))
        self.dog.check([probe(alive=False, revive=revive)], 2000.0)
        self.dog.check([probe(alive=False, enabled=False, revive=revive)], 9000.0)
        self.assertEqual(revive.call_count, 1)
        self.assertEqual(self.sent.kinds(), [wd.DEAD, wd.REVIVE_FAILED])
        self.assertEqual(self.dog.incidents, {})

    def test_unknown_status_is_not_off_and_not_on(self):
        revive = mock.Mock(return_value=True)
        self.dog.check([probe(alive=False, enabled=None, revive=revive)], 2000.0)
        revive.assert_not_called()
        self.assertEqual(self.sent.sent, [])

    def test_alive_but_stalled_alerts_only_and_never_doubles(self):
        revive = mock.Mock(return_value=True)
        for now in (1700.0, 1800.0, 5000.0):
            self.dog.check([probe(alive=True, heartbeat_ts=1000.0, revive=revive)], now)
        revive.assert_not_called()
        self.assertEqual(self.sent.kinds(), [wd.STALLED])
        self.dog.check([probe(alive=True, heartbeat_ts=5050.0, revive=revive)], 5060.0)
        self.dog.check([probe(alive=True, heartbeat_ts=5110.0, revive=revive)], 5120.0)
        self.assertEqual(self.sent.kinds(), [wd.STALLED, wd.RECOVERED])
        revive.assert_not_called()

    def test_a_stalled_thread_that_later_ends_may_be_revived(self):
        revive = mock.Mock(return_value=True)
        self.dog.check([probe(alive=True, heartbeat_ts=1000.0, revive=revive)], 1700.0)
        self.dog.check([probe(alive=False, heartbeat_ts=1000.0, revive=revive)], 1760.0)
        revive.assert_called_once()
        self.assertEqual(self.sent.kinds(), [wd.STALLED, wd.DEAD])

    def test_dead_without_restart_path_alerts_once(self):
        for now in range(2000, 2000 + 60 * 30, 60):
            self.dog.check([probe(key="live_coin", alive=False, heartbeat_ts=None, stale_after_sec=None)], float(now))
        self.assertEqual(self.sent.kinds(), [wd.DEAD])

    def test_failed_revives_back_off_and_stop_at_the_cap(self):
        attempts = []

        def revive():
            attempts.append(now)
            raise MemoryError()

        now = 2000.0
        while now < 2000.0 + 6 * 3600:
            self.dog.check([probe(alive=False, revive=revive)], now)
            now += 60.0
        self.assertEqual(len(attempts), wd.REVIVE_MAX_ATTEMPTS)
        gaps = [b - a for a, b in zip(attempts, attempts[1:])]
        self.assertEqual(gaps, [60.0, 120.0, 240.0, 480.0])
        self.assertEqual(self.sent.kinds(), [wd.DEAD, wd.REVIVE_FAILED, wd.GAVE_UP])
        # A page request revives it later: one recovery alert.
        self.dog.check([probe(alive=True, heartbeat_ts=now, revive=revive)], now + 1)
        self.assertEqual(self.sent.kinds()[-1], wd.RECOVERED)

    def test_revived_thread_that_ends_before_its_first_heartbeat_counts_as_failure(self):
        revive = mock.Mock(return_value=True)
        self.dog.check([probe(alive=False, revive=revive)], 2000.0)
        self.dog.check([probe(alive=False, heartbeat_ts=1000.0, revive=revive)], 2060.0)
        self.assertEqual(revive.call_count, 1)  # backoff starts
        self.assertEqual(self.sent.kinds(), [wd.DEAD, wd.REVIVE_FAILED])
        self.dog.check([probe(alive=False, heartbeat_ts=1000.0, revive=revive)], 2120.0)
        self.assertEqual(revive.call_count, 2)

    def test_idle_off_hours_loop_with_fresh_heartbeat_is_not_a_stall(self):
        # Nothing ran for hours (market closed), but the loop stamps every pass.
        for now in (30000.0, 30060.0, 60000.0):
            self.dog.check([probe(alive=True, heartbeat_ts=now - 3)], now)
        self.assertEqual(self.sent.sent, [])

    def test_alert_failure_never_stops_the_check(self):
        dog = wd.Watchdog(notify=mock.Mock(side_effect=OSError("discord down")))
        revive = mock.Mock(return_value=True)
        dog.check([{"key": "broken"}, probe(alive=False, revive=revive)], 2000.0)
        revive.assert_called_once()


class WatchdogThreadTests(unittest.TestCase):
    def env(self):
        self.release = threading.Event()

        def sleep(_sec):
            self.release.wait(5)
            raise SystemExit()  # ends the fake watchdog thread quietly

        fake_time = NS(sleep=sleep, time=lambda: 1000.0)
        sys_ns = NS(argv=["wiz", "run"])
        model = NS(Watchdog=wd.Watchdog, CHECK_INTERVAL_SEC=60)
        env = {"_os": os, "_sys": sys_ns, "threading": threading, "time": fake_time,
               "_WATCHDOG_KEY": "_stock8_worker_watchdog", "_WATCHDOG_LOCK": threading.Lock(),
               "wiz": NS(server=NS(app=NS(flask=flask.Flask("watchdog-test"))))}
        module_env(env)
        exec_methods(("_ensure_worker_watchdog",), env)
        obj = NS(model=lambda name: model, _watchdog_notify=lambda *a: None, _watchdog_probes=lambda: [])
        return env, sys_ns, obj

    def test_one_watchdog_thread_per_process(self):
        env, sys_ns, obj = self.env()
        results = []
        barrier = threading.Barrier(6)

        def start():
            barrier.wait()
            results.append(env["_ensure_worker_watchdog"](obj))

        threads = [threading.Thread(target=start) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        registry = sys_ns.__dict__["_stock8_worker_watchdog"]
        try:
            self.assertEqual(sorted(results), [False] * 5 + [True])
            self.assertEqual(registry["starts"], 1)
            self.assertFalse(env["_ensure_worker_watchdog"](obj))
        finally:
            self.release.set()

    def test_disabled_by_environment_and_build(self):
        env, sys_ns, obj = self.env()
        with mock.patch.dict(os.environ, {"STOCK8_WORKER_WATCHDOG": "off"}):
            self.assertFalse(env["_ensure_worker_watchdog"](obj))
        sys_ns.argv = ["wiz", "build"]
        self.assertFalse(env["_ensure_worker_watchdog"](obj))
        self.assertNotIn("_stock8_worker_watchdog", sys_ns.__dict__)


class PaperProbeTests(unittest.TestCase):
    """_watchdog_paper_probes + the existing start path, end to end."""

    def setUp(self):
        self.app = flask.Flask("paper-watchdog-test")
        self.app.secret_key = "test-only"
        self.sys_ns = NS(argv=[])
        self.env = exec_methods(("_watchdog_paper_probes", "_watchdog_paper_reviver"), {
            "_sys": self.sys_ns, "_PAPER_WORKER_STATE_PREFIX": "_trading_daytrade_worker_state:paper:",
            "_USTH_WORKER_KEY": "_stock8_paper_us_trend_hold_worker",
            "_WATCHDOG_STALE_SEC": {"paper_worker": 600, "paper_slow_task": 1800},
            "wiz": NS(server=NS(app=NS(flask=self.app)))})
        self.state = {"thread": FakeThread(alive=False), "heartbeat_ts": 1000.0, "last_run_at": "2026-12-07 10:49:06"}
        setattr(self.sys_ns, "_trading_daytrade_worker_state:paper:admin", self.state)
        self.lanes = ["ks_exit"]
        self.started_as = []
        test = self

        def ensure(_self, owner=None):
            test.started_as.append((owner, flask.session.get("id")))
            if not test.state["thread"].is_alive():
                test.state["thread"] = FakeThread(alive=True)

        attrs = {name: self.env[name] for name in ("_watchdog_paper_probes", "_watchdog_paper_reviver")}
        attrs.update(_paper_watchdog_owner_ok=lambda _self, owner: owner == "admin",
                     _paper_worker_lanes_on=lambda _self: list(test.lanes),
                     _ensure_background_worker=ensure,
                     _worker_state=lambda _self, owner=None: test.state)
        self.obj = type("StructDouble", (), attrs)()
        self.sent = Recorder()
        self.dog = wd.Watchdog(notify=self.sent)

    def check(self, now):
        with self.app.test_request_context("/"):
            return self.dog.check(self.obj._watchdog_paper_probes(), now)

    def test_dead_worker_with_a_lane_on_is_revived_through_the_page_start_path(self):
        self.check(2000.0)
        self.assertEqual(self.started_as, [("admin", "admin")])
        self.assertTrue(self.state["thread"].is_alive())
        self.state["heartbeat_ts"] = 2050.0
        self.check(2060.0)
        self.assertEqual(self.sent.kinds(), [wd.DEAD, wd.REVIVED])
        self.assertEqual(self.sent.sent[0][2], ("admin",))

    def test_all_lanes_off_is_a_no_op(self):
        self.lanes = []
        for now in (2000.0, 2060.0, 2120.0):
            self.check(now)
        self.assertEqual((self.started_as, self.sent.sent), ([], []))

    def test_unreadable_switches_do_not_revive(self):
        self.obj._paper_worker_lanes_on = mock.Mock(side_effect=MemoryError())
        self.check(2000.0)
        self.assertEqual((self.started_as, self.sent.sent), ([], []))

    def test_live_but_stuck_worker_is_never_started_twice(self):
        self.state["thread"] = FakeThread(alive=True)
        self.check(5000.0)
        self.check(5060.0)
        self.assertEqual(self.started_as, [])
        self.assertEqual(self.sent.kinds(), [wd.STALLED])

    def test_off_hours_idle_worker_uses_the_loop_heartbeat_not_last_run(self):
        # last_run_at is hours old (nothing to do), the loop stamp is fresh.
        self.state["thread"] = FakeThread(alive=True)
        self.state["heartbeat_ts"] = 60000.0
        self.check(60030.0)
        self.assertEqual((self.started_as, self.sent.sent), ([], []))

    def test_long_maintenance_or_firegate_stage_is_not_a_stall(self):
        self.state["thread"] = FakeThread(alive=True)
        self.state["heartbeat_slow_task"] = "maintenance"
        self.check(2000.0)  # 1000 s into a VACUUM: within the 1800 s allowance
        self.assertEqual(self.sent.sent, [])
        self.check(3000.0)
        self.assertEqual(self.sent.kinds(), [wd.STALLED])

    def test_owner_without_paper_access_is_not_revived(self):
        setattr(self.sys_ns, "_trading_daytrade_worker_state:paper:member", {"thread": FakeThread(alive=False)})
        self.state["thread"] = FakeThread(alive=True)
        self.state["heartbeat_ts"] = 1999.0
        self.check(2000.0)
        self.assertEqual((self.started_as, self.sent.sent), ([], []))


class LiveProbeTests(unittest.TestCase):
    def setUp(self):
        self.sys_ns = NS(argv=[])
        self.env = exec_methods(("_watchdog_live_probes", "_watchdog_live_job_enabled"), {
            "_sys": self.sys_ns, "_LIVE_POLICY_WORKERS_KEY": "_stock8_live_policy_workers",
            "_COIN_WORKER_KEY": "_stock8_live_coin_worker", "COIN_HARD_LOCKED": False,
            "DAYTRADE_HARD_LOCKED": False,
            "_WATCHDOG_STALE_SEC": {"dispatch": 900, "exit_ks": 600, "entry_ks": 1800, "verify": 600},
            "_WATCHDOG_JOB_LABELS": {"exit_ks": "실거래 국장 단타 청산"}})
        self.policies = {"order_policy_v1:acct": {"owner_user_id": "admin", "daytrade_ks": True, "infinite_buy": False}}
        self.dispatch_starts = []
        self.registry = {"thread": FakeThread(alive=True), "heartbeat_ts": 1990.0, "jobs": {
            ("order_policy_v1:acct", "exit_ks"): {"thread": FakeThread(True), "heartbeat_ts": 1000.0, "status": "checking"},
            ("order_policy_v1:acct", "loc"): {"thread": FakeThread(True), "heartbeat_ts": 1000.0, "status": "off"},
        }}
        setattr(self.sys_ns, "_stock8_live_policy_workers", self.registry)
        test = self
        attrs = {name: self.env[name] for name in ("_watchdog_live_probes", "_watchdog_live_job_enabled")}
        attrs.update(_watchdog_live_policies=lambda _self: test.policies,
                     _ensure_live_policy_workers=lambda _self: test.dispatch_starts.append(1) or True)
        self.obj = type("StructDouble", (), attrs)()
        self.sent = Recorder()
        self.dog = wd.Watchdog(notify=self.sent)

    def test_stuck_on_job_alerts_only_and_off_job_is_ignored(self):
        self.dog.check(self.obj._watchdog_live_probes(), 2000.0)
        self.dog.check(self.obj._watchdog_live_probes(), 2060.0)
        self.assertEqual(self.sent.sent, [(wd.STALLED, "live_job:order_policy_v1:acct:exit_ks", ("admin",))])
        self.assertEqual(self.dispatch_starts, [])

    def test_ended_dispatcher_is_restarted_only_while_a_lane_is_on(self):
        self.registry["thread"] = FakeThread(alive=False)
        self.policies["order_policy_v1:acct"]["daytrade_ks"] = False
        self.registry["jobs"].clear()
        self.dog.check(self.obj._watchdog_live_probes(), 2000.0)
        self.assertEqual((self.dispatch_starts, self.sent.sent), ([], []))
        self.policies["order_policy_v1:acct"]["daytrade_ks"] = True
        self.dog.check(self.obj._watchdog_live_probes(), 2060.0)
        self.assertEqual(self.dispatch_starts, [1])
        self.assertEqual(self.sent.kinds(), [wd.DEAD])

    def test_policy_read_failure_is_unknown(self):
        self.registry["thread"] = FakeThread(alive=False)
        self.obj._watchdog_live_policies = mock.Mock(side_effect=OSError("db locked"))
        self.dog.check(self.obj._watchdog_live_probes(), 2000.0)
        self.assertEqual((self.dispatch_starts, self.sent.sent), ([], []))


class LiveDispatcherRestartTests(unittest.TestCase):
    """The real _ensure_live_policy_workers: an ended dispatcher starts again,
    a running one is kept, and running account jobs are not doubled."""

    def setUp(self):
        self.hold = threading.Event()
        self.sys_ns = NS(argv=[])

    def tearDown(self):
        self.hold.set()

    def struct_class(self):
        """One wiz.model() execution: a new Struct class, its own module globals."""
        hold = self.hold

        def sleep(_sec):
            hold.wait(10)
            raise SystemExit()  # ends the fake dispatcher quietly

        env = module_env({"_sys": self.sys_ns, "_LIVE_POLICY_WORKERS_KEY": "_stock8_live_policy_workers",
                          "time": NS(sleep=sleep, time=lambda: 1000.0),
                          "Struct": NS(_worker_lock=threading.Lock())})  # a per-class lock: must not be used
        exec_methods(("_ensure_live_policy_workers",), env)
        obj = NS(orm=NS(use=lambda *a, **k: NS(rows=lambda **kw: [])), _maybe_trim_trade_logs=lambda: None)
        return lambda: env["_ensure_live_policy_workers"](obj)

    def registry(self, thread):
        registry = {"jobs": {("order_policy_v1:acct", "exit_ks"): {"thread": FakeThread(alive=True)}},
                    "error": "", "thread": thread}
        setattr(self.sys_ns, "_stock8_live_policy_workers", registry)
        return registry

    def test_restart_keeps_jobs_and_never_doubles_a_live_dispatcher(self):
        registry = self.registry(FakeThread(alive=False))
        live_job = registry["jobs"][("order_policy_v1:acct", "exit_ks")]["thread"]
        ensure = self.struct_class()
        self.assertTrue(ensure())
        first = registry["thread"]
        self.assertTrue(first.is_alive())
        self.assertFalse(ensure())
        self.assertIs(registry["thread"], first)
        self.assertIs(registry["jobs"][("order_policy_v1:acct", "exit_ks")]["thread"], live_job)
        self.assertEqual(registry["dispatch_starts"], 1)

    def test_two_struct_classes_restarting_at_once_start_one_dispatcher(self):
        registry = self.registry(SlowDeadThread())
        starters = [self.struct_class(), self.struct_class()]  # a page request and the watchdog
        barrier, results = threading.Barrier(2), []

        def run(ensure):
            barrier.wait()
            results.append(ensure())

        threads = [threading.Thread(target=run, args=(ensure,)) for ensure in starters]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(registry["dispatch_starts"], 1)

    def test_watchdog_off_keeps_the_old_no_restart_behaviour(self):
        registry = self.registry(FakeThread(alive=False))
        with mock.patch.dict(os.environ, {"STOCK8_WORKER_WATCHDOG": "off"}):
            self.assertFalse(self.struct_class()())
        self.assertNotIn("dispatch_starts", registry)
        self.assertFalse(registry["thread"].is_alive())


class PaperStartRaceTests(unittest.TestCase):
    def test_two_struct_classes_reviving_at_once_start_one_paper_worker(self):
        sys_ns = NS(argv=[])
        hold = threading.Event()
        loops = []
        key = "_trading_daytrade_worker_state:paper:admin"
        setattr(sys_ns, key, {"generation": 1, "thread": SlowDeadThread(), "engine_id": 0, "daytrade_model_id": 0})

        def struct_class():
            env = module_env({"_sys": sys_ns, "PAPER_MODE": True,
                              "Struct": NS(_worker_lock=threading.Lock(), _worker_started=False,
                                           _worker_thread=None, _worker_force_run=False)})
            exec_methods(("_ensure_background_worker", "_worker_state"), env)

            def loop(_self, generation):
                loops.append(generation)
                hold.wait(5)

            attrs = {name: env[name] for name in ("_ensure_background_worker", "_worker_state")}
            attrs.update(_current_user_id=lambda _self: "admin", _ensure_worker_watchdog=lambda _self: False,
                         _ensure_paper_trend_hold_worker=lambda _self: None,
                         _daytrade_engine_model=lambda _self: object(), _daytrade_model=lambda _self: object(),
                         _account_worker_target=lambda _self, fn, owner=None: fn,
                         _background_worker_loop=loop, _remember_paper_worker_owner=lambda _self, owner: None)
            return type("StructDouble", (), attrs)()

        objs = [struct_class(), struct_class()]  # a page request and the watchdog
        barrier = threading.Barrier(2)

        def run(obj):
            barrier.wait()
            obj._ensure_background_worker(owner="admin")

        threads = [threading.Thread(target=run, args=(obj,)) for obj in objs]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
            state = getattr(sys_ns, key)
            self.assertEqual(state["generation"], 2)
            self.assertTrue(state["thread"].is_alive())
            threading.Event().wait(0.2)
            self.assertEqual(loops, [2])
        finally:
            hold.set()


class Stop(BaseException):
    pass


class WorkerLoopHardeningTests(unittest.TestCase):
    def test_failing_error_handler_does_not_end_the_paper_loop(self):
        """12-07: the handler re-read the DB after a memory error and raised
        again, which ended the thread. The loop must go on to the next pass."""
        sleeps, stamps = [], []

        def sleep(sec):
            sleeps.append(sec)
            if len(sleeps) >= 3:
                raise Stop()

        clock = iter(range(1000, 2000))
        state = {"generation": 1}
        env = exec_methods(("_background_worker_loop", "_publish_worker_loop_error"), {
            "time": NS(sleep=sleep, time=lambda: float(next(clock))), "threading": threading,
            "_kst_now": lambda: datetime.datetime(2026, 12, 7, 10, 49),
            "_normalize_kst_timestamp": lambda v: v, "DAYTRADE_HARD_LOCKED": False,
            "Struct": NS(_worker_thread=None, _worker_started=True, _worker_force_run=False)})

        def interval():
            stamps.append(state.get("heartbeat_ts"))
            raise MemoryError()

        obj = NS(_worker_state=lambda: state, _worker_interval_sec=interval)
        obj._publish_worker_loop_error = lambda st, e: env["_publish_worker_loop_error"](obj, st, e)
        with self.assertRaises(Stop):
            env["_background_worker_loop"](obj, 1)
        self.assertEqual(sleeps, [5, 5, 5])
        self.assertEqual(len(set(stamps)), 3)  # a fresh stamp on each of the 3 passes
        self.assertEqual(state["loop_handler_error"], "MemoryError")

    def test_live_account_job_stamps_its_heartbeat_while_off(self):
        tree = ast.parse(STRUCT.read_text(encoding="utf-8-sig"))
        outer = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_ensure_live_policy_workers")
        fn = next(n for n in ast.walk(outer) if isinstance(n, ast.FunctionDef) and n.name == "account_job")
        state = {}
        app = flask.Flask("job-test")
        app.secret_key = "test-only"
        engine = mock.Mock()
        trading = NS(order_policy=NS(_key=lambda: "acct", read=lambda: {}, daytrade_allowed=lambda: True),
                     daytrade_engine=engine, get_config=lambda *a: "1")

        def sleep(_sec):
            raise Stop()

        scope = {"registry": {"jobs": {("acct", "exit_ks"): state}}, "wiz": NS(server=NS(app=NS(flask=app))),
                 "Struct": lambda: trading, "_kst_now": lambda: datetime.datetime(2026, 12, 7, 3),
                 "time": NS(sleep=sleep, time=lambda: 4242.0)}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "<job>", "exec"), scope)
        with self.assertRaises(Stop):
            scope["account_job"]("acct", "admin", "exit_ks")
        self.assertEqual((state["status"], state["heartbeat_ts"]), ("off", 4242.0))
        engine.execute_exit_watch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
