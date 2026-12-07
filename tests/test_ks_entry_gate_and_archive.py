"""11-30: why new KS entries are blocked, and records kept for later review.

LIVE logged "학습·검증을 통과한 후보가 없습니다" 57 times on 11-30 while the
real cause was that every recommended symbol was locked (order policy
symbols = {}). The gate now names the stage that emptied the list. Display
and history only: the entry decision must stay exactly what it was.

Also covered: the dated recommendation history and the after-close minute
archive of the day's discovery universe.
"""
import builtins
import contextlib
import copy
import datetime
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import test_daytrade_engine_regressions as regressions
from test_daytrade_engine_regressions import _StrategyStub, _engine_with_state

ROOT = pathlib.Path(__file__).resolve().parents[1]
ENGINE = regressions.daytrade_engine
ENGINE_REL = "src/portal/trading/model/struct/daytrade_engine.py"
BASE_COMMIT = "732eb63"  # 2640b6d before the 12-03 history rewrite


def _budget(**_kw):
    return {
        "effective_daytrade_seed": 3000000.0, "total_seed_krw": 3000000.0, "used_seed_krw": 0.0,
        "remaining_seed_krw": 3000000.0, "slot_target_count": 2, "available_slot_count": 2,
        "max_symbols": 5, "slot_seed_limit_krw": 1500000.0,
    }


def _row(symbol, strategy="vrev", ready=False, market="KS", issues=None, rank=10.0, name=None):
    return {
        "symbol": symbol, "market": market, "name": name or f"N{symbol}", "strategy_id": strategy,
        "strategy_name": strategy, "trade_ready": ready, "score": rank, "rank_score": rank,
        "validation_return": 1.0, "validation_win_rate": 50.0, "validation_robustness": 1.0,
        "avg_day_range_pct": 9.0, "liquidity_score": 1.0, "last_price": 10000.0,
        "quality_issues": list(issues if issues is not None else ([] if ready else ["승률 25.00%", "거래빈도 1.75/day"])),
    }


def _load_base_engine():
    """The engine as of the base commit, to prove decisions did not change."""
    try:
        source = subprocess.run(["git", "show", f"{BASE_COMMIT}:{ENGINE_REL}"], cwd=ROOT, capture_output=True,
                                check=True, timeout=30).stdout.decode("utf-8")
    except Exception:
        return None
    path = pathlib.Path(tempfile.mkdtemp()) / "daytrade_engine_base.py"
    path.write_text(source, encoding="utf-8")
    builtins.wiz = regressions._WizStub()
    spec = importlib.util.spec_from_file_location("daytrade_engine_base_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BASE_ENGINE = _load_base_engine()


class _Policy:
    """A readable LIVE order policy with no unlocked symbol."""

    def read(self):
        return {"daytrade_ks": True, "symbols": {}}


_READABLE = object()


def _run_candidates(module, payload, allowed=lambda symbol: True, regime="NEUTRAL", paper=False, market="KS",
                    policy=_READABLE, prepare=None):
    builtins.wiz = regressions._WizStub()
    struct = regressions._StructStub(configs={"daytrade_auto_max_symbols": "5"})
    if policy is _READABLE:
        struct.order_policy = _Policy()
    elif policy is not None:
        struct.order_policy = policy
    engine = module.DomesticDaytradeEngine(struct)
    engine._load_state_map = lambda: {}
    engine._save_state_map = lambda payload: None
    engine.shared_budget_status = _budget
    engine.portfolio_usage = lambda **kw: {"active_positions": [], "active_entry_seed_krw": 0.0, "active_cost_krw": 0.0}
    engine.auto_enabled = lambda market="KS": True
    engine.analysis_allowed = allowed
    logs = []
    engine._append_runtime_log = lambda level, message, **kw: logs.append((level, message, kw.get("meta") or {}))
    if prepare is not None:
        prepare(engine)
    _StrategyStub.recommendation_payload = copy.deepcopy(payload)
    snapshot = lambda _self: {"regime": regime, "reason": "test"}
    with patch.object(module, "_PAPER_MODE", paper), \
            patch.object(_StrategyStub, "market_regime_snapshot", snapshot, create=True):
        result = engine.auto_candidates(requested_seed=3000000, market=market)
    _StrategyStub.recommendation_payload = None
    return result, logs


def _decision(result):
    """Everything that drives orders: the candidates handed to execute_live,
    their seeds and the gate decision."""
    guard = (result.get("recommendation") or {}).get("live_quality_guard") or {}
    return {
        "candidates": [(row["symbol"], row["strategy_id"], row.get("entry_seed_krw"), row.get("source"))
                       for row in result.get("candidates", [])],
        "block_new_entries": guard.get("block_new_entries"),
        "trade_ready_count": guard.get("trade_ready_count"),
        "issues": guard.get("issues"),
        "excluded_symbols": [row.get("symbol") for row in result.get("excluded_by_price", []) if row.get("symbol")],
        "paper_exploration": result.get("paper_exploration"),
    }


class _BrokenPolicy:
    def read(self):
        raise RuntimeError("주문 권한 데이터 오류: 주문을 차단합니다.")


SCENARIOS = {
    "policy_missing": dict(payload={"leaderboard": [_row("060720"), _row("263860")]},
                           allowed=lambda symbol: False, policy=None),
    "policy_unreadable": dict(payload={"leaderboard": [_row("060720"), _row("263860")]},
                              allowed=lambda symbol: False, policy=_BrokenPolicy()),
    "all_locked": dict(payload={"leaderboard": [_row("060720", "volume_breakout"), _row("263860")]},
                       allowed=lambda symbol: False),
    "non_live_strategy": dict(payload={"leaderboard": [_row("009150", "shadow_only", ready=True), _row("000001")]},
                              allowed=lambda symbol: symbol == "009150"),
    "regime": dict(payload={"leaderboard": [_row("247540", market="KQ", ready=True)]}, regime="RISK_OFF"),
    "quality": dict(payload={"leaderboard": [_row("060720", "volume_breakout", name="KH바텍"), _row("263860")]}),
    "ready": dict(payload={"leaderboard": [_row("005380", ready=True), _row("263860")]}),
    "empty": dict(payload={"leaderboard": [], "quality_guard": {"block_new_entries": True, "issues": ["no data"]}}),
    "partly_locked_quality": dict(payload={"leaderboard": [_row("060720"), _row("263860")]},
                                  allowed=lambda symbol: symbol == "263860"),
    "paper_exploration": dict(payload={"leaderboard": [_row("060720"), _row("263860")]}, paper=True),
    "us_quality": dict(payload={"leaderboard": [_row("TQQQ", "us_premarket", market="US")]}, market="US"),
    "us_ready": dict(payload={"leaderboard": [_row("TQQQ", "us_premarket", market="US", ready=True)]}, market="US"),
}


class EntryGateClassificationTests(unittest.TestCase):
    def setUp(self):
        ENGINE.DomesticDaytradeEngine._ENTRY_GATE_HISTORY_STATE.clear()

    def _gate(self, name):
        result, logs = _run_candidates(ENGINE, **SCENARIOS[name])
        return result, logs, result["recommendation"]["live_quality_guard"]

    def _block_log(self, logs):
        return [message for level, message, _meta in logs if message.startswith("단타 신규 진입 차단")]

    def test_all_locked_names_the_lock(self):
        result, logs, guard = self._gate("all_locked")
        self.assertEqual(guard["block_category"], "lock")
        self.assertEqual(guard["filtered_counts"]["leaderboard"], 2)
        self.assertEqual(guard["filtered_counts"]["locked"], 2)
        self.assertEqual(self._block_log(logs),
                         ["단타 신규 진입 차단 (KS): 종목 잠금으로 후보 없음 (추천 2개 모두 잠김 · 잠금 해제는 사용자 직접)"])
        gate = [row for row in result["excluded_by_price"] if not row.get("symbol")][0]
        self.assertEqual(gate["name"], "종목 잠금")
        self.assertEqual(result["quality_guard"]["block_category"], "lock")
        # The quality guard's own fields are untouched.
        self.assertEqual(guard["issues"], ["실주문 가능한 후보가 없습니다."])

    def test_unreadable_or_missing_policy_does_not_suggest_unlocking(self):
        for name in ("policy_missing", "policy_unreadable"):
            with self.subTest(name):
                result, logs, guard = self._gate(name)
                self.assertEqual(guard["block_category"], "policy_unavailable")
                message = self._block_log(logs)[0]
                self.assertIn("주문 정책을 읽지 못해 후보 없음", message)
                self.assertNotIn("잠금 해제", message)
                self.assertEqual(result["candidates"], [])
                gate = [row for row in result["excluded_by_price"] if not row.get("symbol")][0]
                self.assertEqual(gate["name"], "주문 정책 확인 불가")

    def test_a_failing_label_keeps_the_original_guard_and_the_cycle(self):
        def broken(*_a, **_k):
            raise ValueError("label bug")

        for name in ("all_locked", "ready", "quality"):
            with self.subTest(name):
                ENGINE.DomesticDaytradeEngine._ENTRY_GATE_HISTORY_STATE.clear()
                expected, _ = _run_candidates(ENGINE, **SCENARIOS[name])
                result, logs = _run_candidates(
                    ENGINE, **SCENARIOS[name], prepare=lambda engine: setattr(engine, "_annotate_entry_gate", broken))
                self.assertEqual(_decision(result), _decision(expected))
                guard = result["recommendation"]["live_quality_guard"]
                self.assertNotIn("block_category", guard)
                self.assertTrue(any(m.startswith("진입 차단 사유 표시 실패 (KS): ValueError") for _l, m, _ in logs))
                if guard["block_new_entries"]:
                    # Without a label the old wording (the guard's issues) is used.
                    self.assertTrue(self._block_log(logs)[0].startswith("단타 신규 진입 차단 (KS): "))

    def test_strategy_stage(self):
        _result, logs, guard = self._gate("non_live_strategy")
        self.assertEqual(guard["block_category"], "strategy")
        self.assertEqual(guard["filtered_counts"]["locked"], 1)
        self.assertEqual(guard["filtered_counts"]["strategy_blocked"], 1)
        self.assertIn("실거래 허용 전략 후보 없음", self._block_log(logs)[0])

    def test_regime_stage(self):
        _result, logs, guard = self._gate("regime")
        self.assertEqual(guard["block_category"], "regime")
        self.assertEqual(guard["filtered_counts"]["regime_excluded"], 1)
        self.assertIn("레짐 제외로 후보 없음 (시장 레짐 RISK_OFF · 1개 제외", self._block_log(logs)[0])

    def test_quality_stage_names_the_top_candidate(self):
        _result, logs, guard = self._gate("quality")
        self.assertEqual(guard["block_category"], "quality")
        self.assertEqual(self._block_log(logs)[0],
                         "단타 신규 진입 차단 (KS): 품질 기준 미달 (1순위 KH바텍 volume_breakout: 승률 25.00%, 거래빈도 1.75/day · 후보 2개 중 통과 0)")

    def test_partly_locked_is_still_a_quality_block(self):
        _result, logs, guard = self._gate("partly_locked_quality")
        self.assertEqual(guard["block_category"], "quality")
        self.assertIn("잠김 1개 제외", self._block_log(logs)[0])

    def test_no_candidates(self):
        _result, logs, guard = self._gate("empty")
        self.assertEqual(guard["block_category"], "no_candidates")
        self.assertEqual(self._block_log(logs), ["단타 신규 진입 차단 (KS): 학습 후보 없음 (no data)"])

    def test_not_blocked_has_no_category_and_no_block_log(self):
        result, logs, guard = self._gate("ready")
        self.assertFalse(guard["block_new_entries"])
        self.assertEqual(guard["block_category"], "")
        self.assertEqual(self._block_log(logs), [])
        # The gate is all-or-nothing: with one ready row the others stay candidates (unchanged).
        self.assertEqual([row["symbol"] for row in result["candidates"]], ["005380", "263860"])

    def test_us_path_uses_the_same_labels(self):
        _result, logs, guard = self._gate("us_quality")
        self.assertEqual(guard["block_category"], "quality")
        self.assertTrue(self._block_log(logs)[0].startswith("단타 신규 진입 차단 (US): 품질 기준 미달"))

    def test_paper_exploration_keeps_the_underlying_category(self):
        result, logs, guard = self._gate("paper_exploration")
        self.assertFalse(guard["block_new_entries"])
        self.assertTrue(guard["paper_exploration"])
        self.assertEqual(guard["block_category"], "quality")
        self.assertEqual(self._block_log(logs), [])
        self.assertEqual(len(result["candidates"]), 2)

    def test_auto_cycle_message_and_wait_summary_name_the_cause(self):
        engine, _ = _engine_with_state({}, [])
        engine._hard_locked = lambda: False
        engine.auto_enabled = lambda market="KS": True
        engine._daytrade_market_open = lambda market="KS": True
        engine._append_runtime_log = lambda *a, **k: None
        engine.daily_loss_status = lambda **kw: {}
        engine.shared_budget_status = lambda **kw: {}
        engine.portfolio_usage = lambda **kw: {}
        engine._with_regime_trend_candidates = lambda rows, payload, market="KS": rows
        engine._with_momentum_candidates = lambda rows, payload, market="KS": rows
        engine._without_paused_entries = lambda rows, market="KS": rows
        gate = {"symbol": "", "name": "종목 잠금", "last_price": 0, "reason": "신규 진입 차단: x",
                "block_category": "lock", "block_reason": "종목 잠금으로 후보 없음 (추천 12개 모두 잠김 · 잠금 해제는 사용자 직접)",
                "filtered_counts": {"leaderboard": 12, "locked": 12, "strategy_blocked": 0, "regime_excluded": 0,
                                    "eligible": 0, "trade_ready": 0}}
        engine.auto_candidates = lambda **kw: {"effective_seed": 1165771.0, "remaining_seed_krw": 1165771.0,
                                               "candidates": [], "excluded_by_price": [gate]}
        engine.execute_live = MagicMock()
        engine.execute_live.return_value = {}
        result = engine.kr_auto_cycle(requested_seed=5000000)
        engine.execute_live.assert_not_called()
        self.assertEqual(result["message"], "신규 진입 차단: 종목 잠금으로 후보 없음 (추천 12개 모두 잠김 · 잠금 해제는 사용자 직접)")
        self.assertEqual(result["entry_block"]["category"], "lock")
        self.assertEqual(result["wait_summary"]["state_label"], "종목 잠금")
        self.assertEqual(result["wait_summary"]["reason_summary"], [{"reason": "잠김", "count": 12}])

        # A failing display helper drops only the display fields.
        engine._entry_block_wait_summary = MagicMock(side_effect=ValueError("bug"))
        result = engine.kr_auto_cycle(requested_seed=5000000)
        self.assertNotIn("wait_summary", result)
        self.assertEqual(result["entry_block"]["category"], "lock")
        engine._entry_block_from = MagicMock(side_effect=ValueError("bug"))
        result = engine.kr_auto_cycle(requested_seed=5000000)
        self.assertNotIn("entry_block", result)
        self.assertIn("results", result)

    def test_a_cycle_that_bought_shows_no_block_summary_and_keeps_its_results(self):
        engine, _ = _engine_with_state({}, [])
        engine._hard_locked = lambda: False
        engine.auto_enabled = lambda market="KS": True
        engine._daytrade_market_open = lambda market="KS": True
        engine._append_runtime_log = lambda *a, **k: None
        engine.daily_loss_status = lambda **kw: {}
        engine.shared_budget_status = lambda **kw: {}
        engine.portfolio_usage = lambda **kw: {}
        trend_row = {"symbol": "122630", "market": "KS", "name": "KODEX 레버리지", "strategy_id": "paper_regime_trend",
                     "source": "regime_trend", "entry_seed_krw": 1000000.0, "last_price": 50000.0}
        engine._with_regime_trend_candidates = lambda rows, payload, market="KS": [trend_row] + rows
        engine._with_momentum_candidates = lambda rows, payload, market="KS": rows
        engine._without_paused_entries = lambda rows, market="KS": rows
        gate = {"symbol": "", "name": "종목 잠금", "last_price": 0, "reason": "x", "block_category": "lock",
                "block_reason": "종목 잠금으로 후보 없음", "filtered_counts": {"leaderboard": 2, "locked": 2}}
        engine.auto_candidates = lambda **kw: {"effective_seed": 1165771.0, "remaining_seed_krw": 1165771.0,
                                               "slot_seed_limit_krw": 1165771.0, "candidates": [], "excluded_by_price": [gate]}
        engine.execute_live = MagicMock(return_value={"executed": True, "action": "BUY1", "order_value": 1000000.0})
        engine._entry_block_wait_summary = MagicMock(side_effect=AssertionError("must not run after a fill"))
        result = engine.kr_auto_cycle(requested_seed=5000000)
        self.assertEqual(result["executed_count"], 1)
        self.assertEqual(result["results"][0]["symbol"], "122630")
        self.assertNotIn("wait_summary", result)
        self.assertEqual(result["message"], "국내 단타 자동순환으로 1건의 주문을 실행했습니다.")

    def test_daily_report_shows_the_cause(self):
        spec = importlib.util.spec_from_file_location("t_daily_report_gate", ROOT / "src/portal/trading/model/daily_report.py")
        report = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(report)
        message = "단타 신규 진입 차단 (KS): 종목 잠금으로 후보 없음 (추천 12개 모두 잠김 · 잠금 해제는 사용자 직접)"
        entries = [{"timestamp": f"2026-11-30 09:{m:02d}:00", "level": "warning", "message": message} for m in (35, 40, 45)]
        groups = report.runtime_problems(entries, datetime.date(2026, 11, 30))
        self.assertTrue(groups[0]["message"].startswith(report.ENTRY_BLOCK_PREFIX))
        self.assertIn("종목 잠금으로 후보 없음", report.group_text(groups[0]))


@unittest.skipIf(BASE_ENGINE is None, "git history of the base commit is not available")
class EntryDecisionUnchangedTests(unittest.TestCase):
    """Same inputs through the base-commit engine and this one."""

    def test_every_scenario_makes_the_same_decision(self):
        for name, scenario in SCENARIOS.items():
            with self.subTest(name):
                ENGINE.DomesticDaytradeEngine._ENTRY_GATE_HISTORY_STATE.clear()
                before, before_logs = _run_candidates(BASE_ENGINE, **scenario)
                after, after_logs = _run_candidates(ENGINE, **scenario)
                self.assertEqual(_decision(after), _decision(before))
                self.assertEqual(len([m for _l, m, _ in after_logs if m.startswith("단타 신규 진입 차단")]),
                                 len([m for _l, m, _ in before_logs if m.startswith("단타 신규 진입 차단")]))


class _HistoryFs:
    def __init__(self, root):
        self.root = root
        self.files = {}
        self.write = MagicMock()
        self.write.json.side_effect = lambda path, payload: self.files.__setitem__(path, copy.deepcopy(payload))
        self.read = MagicMock()
        self.read.json.side_effect = lambda path, default=None: copy.deepcopy(self.files.get(path, default))

    def exists(self, path):
        return path in self.files

    def makedirs(self, _path):
        pass

    def abspath(self, path):
        return os.path.join(self.root, path)


def _load_daytrade():
    class TimeStub:
        now_value = datetime.datetime(2026, 11, 30, 14, 59, 0)

        @classmethod
        def now(cls):
            return cls.now_value

    class Wiz:
        project = None

        @staticmethod
        def model(name):
            if name == "portal/trading/kst":
                return TimeStub
            raise AssertionError(name)

    builtins.wiz = Wiz()
    spec = importlib.util.spec_from_file_location("daytrade_history_under_test", ROOT / "src/portal/trading/model/struct/daytrade.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, TimeStub, Wiz


DAYTRADE, TIME, WIZ = _load_daytrade()


class _Struct:
    def __init__(self, configs=None):
        self.configs = dict(configs or {})

    def get_config(self, key, default=None):
        return self.configs.get(key, default)


class RecommendationHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fs = _HistoryFs(self.tmp)
        WIZ.project = type("P", (), {"fs": lambda _self: self.fs})()
        builtins.wiz = WIZ
        TIME.now_value = datetime.datetime(2026, 11, 30, 14, 59, 0)
        state = DAYTRADE.Daytrade._RECO_HISTORY_STATE
        for key in ("last_key", "pruned_day", "hint"):
            state[key].clear()
        state["last_error"] = state["logged_error"] = ""
        self.service = DAYTRADE.Daytrade(_Struct())
        self.dir = os.path.join(self.tmp, "data/paper/daytrade/ks/recommendation_history")

    def _lines(self, day="2026-11-30"):
        path = os.path.join(self.dir, f"{day}.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def _result(self):
        row = {"symbol": "060720", "name": "KH바텍", "strategy_id": "volume_breakout", "trade_ready": False,
               "quality_issues": ["승률 25.00%"], "win_rate": 25.0, "avg_profit": 9233.2,
               "summary": {"day_count": 8, "sell_event_count": 7, "trade_win_rate": 42.86, "big": list(range(50))},
               "validation": {"walk_forward": list(range(50))}}
        return {"selected": {"symbol": "060720", "strategy_id": "volume_breakout"}, "leaderboard": [row],
                "quality_guard": self.service._build_quality_guard([row], {}, market="KS"),
                "requested_seed": 5000000.0, "training_seed": 5000000.0, "price_cap_krw": 1148285.07,
                "aggregate": {"tested_count": 40, "trade_ready_count": 0}, "errors": []}

    def test_each_save_appends_a_compact_dated_line(self):
        self.service._save_recommendation(self._result(), market="KS")
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(line["at"], "2026-11-30 14:59:00")
        self.assertEqual(line["price_cap_krw"], 1148285.07)
        self.assertEqual(line["quality_guard"]["block_category"], "quality")
        self.assertEqual(line["leaderboard"][0]["quality_issues"], ["승률 25.00%"])
        self.assertEqual(line["leaderboard"][0]["sell_event_count"], 7)
        self.assertNotIn("summary", line["leaderboard"][0])
        self.assertNotIn("validation", line["leaderboard"][0])
        # recommendation.json itself is still written.
        self.assertIn("data/paper/daytrade/ks/recommendation.json", self.fs.files)

    def test_ks_double_save_is_recorded_once_with_the_discovery_list(self):
        self.service._set_recommendation_history_hint("KS", ["005930", "060720"])
        result = self._result()
        self.service._save_recommendation(result, market="KS")
        result["discovery_symbols"] = ["005930", "060720"]
        TIME.now_value = datetime.datetime(2026, 11, 30, 14, 59, 1)
        self.service._save_recommendation(result, market="KS")
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["discovery_symbols"], ["005930", "060720"])

    def test_entry_gate_events_append(self):
        self.assertTrue(self.service.append_recommendation_history({"kind": "entry_gate", "block_category": "lock"}, market="KS"))
        self.assertEqual(self._lines()[0]["block_category"], "lock")

    def test_old_files_are_pruned_and_today_is_kept(self):
        os.makedirs(self.dir)
        for day in ("2026-09-01", "2026-10-15", "2026-11-29"):
            with open(os.path.join(self.dir, f"{day}.jsonl"), "w", encoding="utf-8") as handle:
                handle.write("{}\n")
        self.service._save_recommendation(self._result(), market="KS")
        self.assertEqual(sorted(os.listdir(self.dir)), ["2026-10-15.jsonl", "2026-11-29.jsonl", "2026-11-30.jsonl"])

    def test_size_cap_drops_oldest_files_first(self):
        os.makedirs(self.dir)
        for day in ("2026-11-27", "2026-11-28", "2026-11-29"):
            with open(os.path.join(self.dir, f"{day}.jsonl"), "w", encoding="utf-8") as handle:
                handle.write("x" * 700_000)
        service = DAYTRADE.Daytrade(_Struct({"daytrade_recommendation_history_max_mb": "1"}))
        service._save_recommendation(self._result(), market="KS")
        self.assertEqual(sorted(os.listdir(self.dir)), ["2026-11-29.jsonl", "2026-11-30.jsonl"])

    def test_a_failing_history_write_never_reaches_the_caller(self):
        self.fs.abspath = MagicMock(side_effect=OSError("disk full"))
        result = self._result()
        self.service._save_recommendation(result, market="KS")  # must not raise
        self.assertIn("data/paper/daytrade/ks/recommendation.json", self.fs.files)
        self.assertIn("disk full", self.service.recommendation_history_error()["message"])
        self.assertFalse(self.service.append_recommendation_history({"kind": "entry_gate"}, market="KS"))

    def test_a_failing_prune_still_reports_the_write_and_retries(self):
        self.service._prune_recommendation_history = MagicMock(side_effect=PermissionError("locked"))
        self.assertTrue(self.service.append_recommendation_history({"kind": "entry_gate"}, market="KS"))
        self.assertEqual(len(self._lines()), 1)
        self.assertIn("locked", self.service.recommendation_history_error()["message"])
        self.assertTrue(self.service.append_recommendation_history({"kind": "entry_gate", "n": 2}, market="KS"))
        self.assertEqual(self.service._prune_recommendation_history.call_count, 2)  # not marked done
        self.service._prune_recommendation_history = MagicMock()
        self.service.append_recommendation_history({"kind": "entry_gate", "n": 3}, market="KS")
        self.service.append_recommendation_history({"kind": "entry_gate", "n": 4}, market="KS")
        self.assertEqual(self.service._prune_recommendation_history.call_count, 1)

    def test_a_full_day_file_stops_appending(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, "2026-11-30.jsonl"), "w", encoding="utf-8") as handle:
            handle.write("x" * DAYTRADE.Daytrade._RECO_HISTORY_MAX_FILE_BYTES)
        self.assertFalse(self.service.append_recommendation_history({"kind": "entry_gate"}, market="KS"))
        self.assertIn("상한", self.service.recommendation_history_error()["message"])

    def test_engine_logs_a_failed_gate_record_without_raising(self):
        engine, _ = _engine_with_state({}, [])
        ENGINE.DomesticDaytradeEngine._ENTRY_GATE_HISTORY_STATE.clear()
        strategy = MagicMock()
        strategy.append_recommendation_history.return_value = False
        strategy.recommendation_history_error.return_value = {"message": "disk full"}
        logs = []
        engine._append_runtime_log = lambda level, message, **kw: logs.append((level, message))
        with patch.object(type(engine), "strategy", property(lambda _self: strategy)):
            engine._record_entry_gate_history({"block_new_entries": True, "block_category": "lock"}, market="KS")
            engine._record_entry_gate_history({"block_new_entries": True, "block_category": "lock"}, market="KS")
        self.assertEqual(strategy.append_recommendation_history.call_count, 1)  # unchanged gate: no second line
        # The strategy's (training snapshot) error is reported once, not per cycle.
        self.assertEqual(logs, [("warning", "추천 이력 기록 실패 (KS): disk full")])


def _session_bars(day, count=31, first="09:00", last="15:30"):
    """`count` bars from `first` to `last` (the archive checks the span)."""
    start = datetime.datetime.strptime(f"{day} {first}", "%Y-%m-%d %H:%M")
    end = datetime.datetime.strptime(f"{day} {last}", "%Y-%m-%d %H:%M")
    step = (end - start) / max(1, count - 1)
    return [{"date": day, "time": (start + step * i).strftime("%H:%M"), "close": 1.0} for i in range(count)]


class UniverseMinuteArchiveTests(unittest.TestCase):
    DAY = "2026-11-30"

    def setUp(self):
        ENGINE.DomesticDaytradeEngine._KS_UNIVERSE_STATE.clear()
        self.tmp = tempfile.mkdtemp()
        _StrategyStub.recommendation_payload = {
            "generated_at": "2026-11-30 14:59:53",
            "discovery_symbols": ["005930", "060720", "069500", "263860"],
            "leaderboard": [{"symbol": "060720"}, {"symbol": "437730"}],
        }

    def tearDown(self):
        _StrategyStub.recommendation_payload = None

    def _engine(self, now=datetime.datetime(2026, 11, 30, 15, 45), bars=None, auto=True, configs=None):
        engine, _ = _engine_with_state({}, [], configs=configs)
        engine._now = lambda: now
        engine._ks_holiday = lambda _now: False
        engine.auto_enabled = lambda market="KS": auto
        fs = _HistoryFs(self.tmp)
        engine._fs = lambda: fs
        broker = MagicMock()
        broker.request_options.side_effect = lambda **_k: contextlib.nullcontext()
        default = lambda symbol, **_k: _session_bars(self.DAY, 31)
        broker.get_domestic_minute_bars.side_effect = bars or default
        engine.struct.kis_api = broker
        self.logs = []
        engine._append_runtime_log = lambda level, message, **kw: self.logs.append((level, message))
        self.sleeps = []
        self.clock = [100.0]
        return engine, fs, broker

    def _pass(self, engine, **kw):
        def sleep(seconds):
            self.sleeps.append(seconds)
            self.clock[0] += seconds
        return engine.archive_ks_universe_minute_bars(sleep=sleep, clock=lambda: self.clock[0], **kw)

    def _saved(self, engine):
        path = os.path.join(self.tmp, engine._ks_universe_archive_path(self.DAY))
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_off_does_nothing(self):
        engine, fs, broker = self._engine(auto=False)
        self.assertEqual(self._pass(engine)["status"], "off")
        broker.get_domestic_minute_bars.assert_not_called()
        self.assertEqual(fs.files, {})
        fs.read.json.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, engine._ks_universe_archive_dir())))

    def test_never_runs_on_live(self):
        engine, fs, broker = self._engine()
        with patch.object(ENGINE, "_PAPER_MODE", False):
            engine.struct.live_data_scope = "scope"
            result = self._pass(engine)
        self.assertEqual(result["status"], "disabled")
        broker.get_domestic_minute_bars.assert_not_called()
        self.assertEqual(fs.files, {})

    def test_disabled_switch_and_windows_make_no_calls(self):
        cases = [
            (dict(configs={"daytrade_ks_universe_archive_enabled": "false"}), "disabled"),
            (dict(now=datetime.datetime(2026, 11, 30, 15, 30)), "waiting"),
            (dict(now=datetime.datetime(2026, 11, 30, 17, 0)), "window_closed"),
            (dict(now=datetime.datetime(2026, 11, 29, 16, 0)), "holiday"),
        ]
        for kwargs, status in cases:
            engine, fs, broker = self._engine(**kwargs)
            self.assertEqual(self._pass(engine)["status"], status)
            broker.get_domestic_minute_bars.assert_not_called()
            self.assertEqual(fs.files, {})

    def test_fills_over_passes_then_is_idempotent(self):
        engine, fs, broker = self._engine()
        statuses = [self._pass(engine)["status"] for _ in range(2)]
        self.assertEqual(statuses, ["partial", "saved"])
        payload = self._saved(engine)
        # Leaderboard first, then discovery; the existing format is kept.
        self.assertEqual(payload["universe"]["symbols"], ["060720", "437730", "005930", "069500", "263860"])
        self.assertEqual(sorted(payload["bars"]), ["005930", "060720", "069500", "263860", "437730"])
        self.assertEqual(payload["source"], "kis_inquire_time_itemchartprice")
        calls = broker.get_domestic_minute_bars.call_count
        self.assertEqual(calls, 5)
        self.assertEqual(self._pass(engine)["status"], "done")
        self.assertEqual(broker.get_domestic_minute_bars.call_count, calls)
        self.assertTrue(any("국장 유니버스 분봉 보관 완료" in message for _level, message in self.logs))

    def test_symbols_already_in_the_etf_archive_are_not_fetched_again(self):
        engine, fs, broker = self._engine()
        fs.files[engine._ks_minute_archive_path(self.DAY)] = {"bars": {"069500": [{"close": 1.0}]}}
        for _ in range(3):
            self._pass(engine)
        fetched = [call.args[0] for call in broker.get_domestic_minute_bars.call_args_list]
        self.assertNotIn("069500", fetched)
        payload = self._saved(engine)
        self.assertEqual(payload["universe"]["in_etf_archive"], ["069500"])

    def test_failures_are_recorded_not_saved_as_empty_bars(self):
        def bars(symbol, **_k):
            if symbol == "437730":
                raise RuntimeError("KIS 프로세스 간 호출 대기 한도 초과")
            if symbol == "263860":
                return []
            return _session_bars(self.DAY, 5)
        engine, fs, broker = self._engine(bars=bars)
        results = [self._pass(engine, max_symbols=3) for _ in range(4)]
        payload = self._saved(engine)
        self.assertNotIn("437730", payload["bars"])
        self.assertNotIn("263860", payload["bars"])
        self.assertEqual(payload["failures"]["437730"]["attempts"], 3)
        self.assertTrue(payload["failures"]["437730"]["final"])
        self.assertIn("한도 초과", payload["failures"]["437730"]["error"])
        self.assertEqual(payload["failures"]["263860"]["error"], "no bars")
        self.assertEqual([r["status"] for r in results], ["partial", "partial", "partial", "saved"])
        self.assertEqual(results[3]["failed"], ["263860", "437730"])
        # Three attempts each for the two failing symbols, one for the others.
        self.assertEqual(broker.get_domestic_minute_bars.call_count, 3 + 6)

    def test_a_truncated_day_is_incomplete_and_retried(self):
        calls = {"n": 0}

        def bars(symbol, **_k):
            if symbol == "060720":
                calls["n"] += 1
                # A late first page (10:00) twice, then the full session.
                return _session_bars(self.DAY, 20, first="10:00") if calls["n"] < 3 else _session_bars(self.DAY, 31)
            if symbol == "437730":
                return _session_bars(self.DAY, 20, last="14:50")  # cut off before the close, every time
            return _session_bars(self.DAY, 31)
        engine, _fs, _broker = self._engine(bars=bars)
        for _ in range(4):
            self._pass(engine, max_symbols=3)
        payload = self._saved(engine)
        self.assertIn("060720", payload["bars"])
        self.assertNotIn("060720", payload["partial_bars"])
        self.assertNotIn("060720", payload["failures"])
        self.assertNotIn("437730", payload["bars"])
        self.assertTrue(payload["failures"]["437730"]["incomplete"])
        self.assertTrue(payload["failures"]["437730"]["final"])
        self.assertTrue(payload["failures"]["437730"]["error"].startswith("incomplete: 09:00~14:50"))
        self.assertEqual(len(payload["partial_bars"]["437730"]), 20)

    def test_the_pass_budget_is_shared_with_the_etf_archive(self):
        engine, _fs, broker = self._engine()
        self.assertEqual(self._pass(engine, max_symbols=0)["status"], "deferred")
        broker.get_domestic_minute_bars.assert_not_called()
        self._pass(engine, max_symbols=1)
        self.assertEqual(broker.get_domestic_minute_bars.call_count, 1)
        self._pass(engine, max_symbols=10)  # never above the pass budget
        self.assertEqual(broker.get_domestic_minute_bars.call_count, 1 + engine._KS_ARCHIVE_PASS_SYMBOL_BUDGET)

    def test_query_uses_a_60_second_timeout(self):
        engine, _fs, broker = self._engine()
        self._pass(engine, max_symbols=1)
        broker.request_options.assert_called_with(timeout=60, retries=1)

    def test_atomic_write_retries_a_busy_target_and_leaves_no_temp_file(self):
        engine, _fs, _broker = self._engine()
        real_replace = os.replace
        attempts = {"n": 0}

        def flaky(src, dst):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise PermissionError("in use")
            return real_replace(src, dst)
        with patch.object(ENGINE.os, "replace", side_effect=flaky):
            engine._write_json_atomic("data/x/test.json", {"a": 1}, sleep=lambda _s: None)
        target = os.path.join(self.tmp, "data/x/test.json")
        with open(target, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"a": 1})
        self.assertEqual([name for name in os.listdir(os.path.dirname(target)) if name.endswith(".tmp")], [])

    def test_paces_calls_and_caps_symbols_per_pass(self):
        engine, _fs, broker = self._engine()
        self._pass(engine)
        self.assertEqual(broker.get_domestic_minute_bars.call_count, 3)
        # 31 bars = 2 pages per symbol at 2 s per page: the next symbol waits
        # 4 s (no time passes inside the stubbed call).
        self.assertEqual(self.sleeps, [4.0, 4.0])

    def test_retention_prunes_only_the_universe_folder(self):
        engine, fs, _broker = self._engine()
        root = os.path.join(self.tmp, engine._ks_universe_archive_dir())
        os.makedirs(root)
        etf_root = os.path.join(self.tmp, f"{engine._data_root()}/ks_minute_archive")
        old_etf = os.path.join(etf_root, "2026-01-05.json")
        with open(old_etf, "w", encoding="utf-8") as handle:
            handle.write("{}")
        for day in ("2026-08-01", "2026-11-27"):
            with open(os.path.join(root, f"{day}.json"), "w", encoding="utf-8") as handle:
                handle.write("{}")
        for _ in range(2):
            self._pass(engine)
        self.assertEqual(sorted(os.listdir(root)), ["2026-11-27.json", "2026-11-30.json"])
        self.assertTrue(os.path.exists(old_etf))

    def test_a_failed_prune_is_retried(self):
        engine, _fs, _broker = self._engine()
        with patch.object(ENGINE.os, "listdir", side_effect=PermissionError("busy")):
            for _ in range(2):
                self._pass(engine)
        marker = ENGINE.DomesticDaytradeEngine._KS_UNIVERSE_STATE.get(f"pruned:{engine._data_root()}", {})
        self.assertNotEqual(marker.get("day"), self.DAY)
        self.assertTrue(any("국장 유니버스 분봉 정리 실패" in message for _level, message in self.logs))
        self._pass(engine)  # "done" pass prunes again and succeeds
        self.assertEqual(ENGINE.DomesticDaytradeEngine._KS_UNIVERSE_STATE[f"pruned:{engine._data_root()}"]["day"], self.DAY)


if __name__ == "__main__":
    unittest.main()


class ArchivePassBudgetTests(unittest.TestCase):
    """The PAPER worker's pass (struct._run_ks_archive_pass)."""

    @classmethod
    def setUpClass(cls):
        import ast
        path = ROOT / "src/portal/trading/model/struct.py"
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Struct")
        fn = next(n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == "_run_ks_archive_pass")
        ns = {}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
        cls.archive_pass = staticmethod(ns["_run_ks_archive_pass"])

    def _engine(self, etf, universe):
        engine = MagicMock()
        engine._KS_ARCHIVE_PASS_SYMBOL_BUDGET = 3
        engine._KS_UNIVERSE_TERMINAL = ENGINE.DomesticDaytradeEngine._KS_UNIVERSE_TERMINAL
        engine.archive_ks_minute_bars.side_effect = etf if callable(etf) else (lambda **kw: etf)
        engine.archive_ks_universe_minute_bars.return_value = universe
        return engine

    def _pass(self, engine, state=None):
        state = {} if state is None else state
        from types import SimpleNamespace
        self.archive_pass(SimpleNamespace(daytrade_engine=engine), state)
        return state

    def test_universe_gets_what_the_etf_archive_left(self):
        cases = [({"status": "partial", "day": "d", "attempted": 3}, 0),
                 ({"status": "saved", "day": "d", "attempted": 1}, 2),
                 ({"status": "done", "day": "d"}, 3)]
        for etf, expected in cases:
            with self.subTest(etf=etf):
                engine = self._engine(etf, {"status": "partial"})
                self._pass(engine)
                engine.archive_ks_minute_bars.assert_called_once_with(max_symbols=3)
                engine.archive_ks_universe_minute_bars.assert_called_once_with(max_symbols=expected)

    def test_an_etf_error_spends_the_pass(self):
        def boom(**_kw):
            raise RuntimeError("x")
        engine = self._engine(boom, {"status": "deferred"})
        self._pass(engine)
        engine.archive_ks_universe_minute_bars.assert_called_once_with(max_symbols=0)

    def test_day_is_done_only_when_both_are(self):
        for universe, done in (({"status": "partial"}, False), ({"status": "deferred"}, False),
                               ({"status": "saved"}, True), ({"status": "off"}, True)):
            with self.subTest(universe=universe):
                state = self._pass(self._engine({"status": "done", "day": "2026-11-30"}, universe))
                self.assertEqual(state.get("ks_archive_day") == "2026-11-30", done)
