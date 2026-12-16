"""KS direction trend: show the rule values in force and warn on missing keys.

12-14: the seven settings the October research fixed for paper_regime_trend
(move 0.5, exit open, stop 2.5, start 10:00, gap-up skip 1.0, gap-up bull
start 09:15, move cap 2.5) had dropped out of trading_config in the 11-08/09
Windows move; the rule ran on code defaults for over a month unnoticed.
These tests cover the display/logging only. Nothing here may change a signal.
"""
import ast
import datetime
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_daytrade_engine_regressions import _StrategyStub, _engine_with_state, daytrade_engine

ROOT = Path(__file__).resolve().parents[1]

RESEARCH = {
    "daytrade_regime_trend_move_pct": "0.5",
    "daytrade_regime_trend_exit_mode": "open",
    "daytrade_regime_trend_stop_pct": "2.5",
    "daytrade_regime_trend_start": "10:00",
    "daytrade_regime_trend_skip_gap_up_pct": "1.0",
    "daytrade_regime_trend_gap_up_bull_start": "09:15",
    "daytrade_regime_trend_max_move_pct": "2.5",
}


class RegimeTrendRulesVisibleTests(unittest.TestCase):
    def setUp(self):
        for patcher in (patch.object(daytrade_engine, "_PAPER_MODE", True),
                        patch.object(_StrategyStub, "_default_profile_for_market", create=True,
                                     new=lambda self, **_k: {})):
            patcher.start()
            self.addCleanup(patcher.stop)
        state = daytrade_engine.DomesticDaytradeEngine._REGIME_RULES_NOTE_STATE
        saved = dict(state)
        state.clear()
        self.addCleanup(lambda: (state.clear(), state.update(saved)))

    def _engine(self, configs, day=16):
        engine, _ = _engine_with_state({}, [], configs=dict(configs))
        engine._now = lambda: datetime.datetime(2026, 12, day, 9, 31)
        engine._data_root = lambda: "test-root"
        engine.logs = []
        engine._append_runtime_log = lambda level, message, **k: engine.logs.append((level, message, k))
        return engine

    # -- status
    def test_all_research_keys_in_the_db(self):
        status = self._engine(RESEARCH).regime_trend_rules_status("KS")
        self.assertTrue(status["enabled"])
        self.assertEqual(status["missing_count"], 0)
        self.assertEqual(status["warning"], "")
        self.assertEqual([rule["source"] for rule in status["rules"]], ["db"] * 7)
        values = {rule["name"]: rule["value"] for rule in status["rules"]}
        self.assertEqual(values, {"move_pct": 0.5, "exit_mode": "open", "stop_pct": 2.5, "start": "10:00",
                                  "skip_gap_up_pct": 1.0, "gap_up_bull_start": "09:15", "max_move_pct": 2.5})
        self.assertIn("추세 기준 ±0.5%[DB]", status["summary"])
        self.assertIn("손절 -2.5%[DB]", status["summary"])
        self.assertEqual(status["end"], "14:30")

    def test_missing_keys_run_on_code_defaults_and_warn(self):
        status = self._engine({}).regime_trend_rules_status("KS")
        self.assertEqual(status["missing_count"], 7)
        self.assertEqual(status["missing_keys"], list(RESEARCH))
        values = {rule["name"]: rule["value"] for rule in status["rules"]}
        self.assertEqual(values, {"move_pct": 1.0, "exit_mode": "vwap", "stop_pct": 1.5, "start": "09:30",
                                  "skip_gap_up_pct": 0.0, "gap_up_bull_start": "", "max_move_pct": 0.0})
        self.assertIn("핵심 설정 7개가 DB에 없어", status["warning"])
        self.assertIn("daytrade_regime_trend_move_pct=±1%", status["warning"])
        self.assertIn("추세 기준 ±1%[기본값]", status["summary"])

    def test_a_blank_or_partial_db_is_reported_per_key(self):
        configs = dict(RESEARCH, daytrade_regime_trend_gap_up_bull_start="")
        configs.pop("daytrade_regime_trend_stop_pct")
        status = self._engine(configs).regime_trend_rules_status("KS")
        self.assertEqual(status["missing_keys"], ["daytrade_regime_trend_stop_pct",
                                                  "daytrade_regime_trend_gap_up_bull_start"])
        by_name = {rule["name"]: rule for rule in status["rules"]}
        self.assertEqual(by_name["stop_pct"]["source"], "default")
        self.assertEqual(by_name["stop_pct"]["value"], 1.5)
        self.assertEqual(by_name["move_pct"]["source"], "db")

    def test_params_read_the_same_values_as_before(self):
        # The optional reader only feeds the default column; the signal path
        # still reads the stored settings.
        engine = self._engine(RESEARCH)
        params = engine._regime_trend_params("KS")
        self.assertEqual((params["move_pct"], params["stop_pct"], params["exit_mode"], params["start"],
                          params["skip_gap_up_pct"], params["gap_up_bull_start"], params["max_move_pct"]),
                         (0.5, 2.5, "open", "10:00", 1.0, "09:15", 2.5))
        self.assertEqual((params["cooldown_min"], params["stop_block_hours"], params["reversal_block"]), (10, 12, False))
        defaults = engine._regime_trend_params("KS", config=lambda key, default="": default)
        self.assertEqual((defaults["move_pct"], defaults["exit_mode"]), (1.0, "vwap"))

    # -- runtime log
    def test_logs_once_a_day_and_again_on_change(self):
        engine = self._engine(RESEARCH)
        engine._note_regime_trend_rules("KS")
        engine._note_regime_trend_rules("KS")
        self.assertEqual([level for level, _m, _k in engine.logs], ["info"])
        level, message, kwargs = engine.logs[0]
        self.assertTrue(message.startswith("방향추세(국내) 적용 규칙 · 추세 기준 ±0.5%[DB]"))
        self.assertEqual(kwargs["strategy_id"], "paper_regime_trend")
        self.assertEqual(kwargs["meta"]["missing_keys"], [])

        engine.struct.configs["daytrade_regime_trend_move_pct"] = "0.7"
        engine._note_regime_trend_rules("KS")
        self.assertEqual(len(engine.logs), 2)
        self.assertIn("±0.7%[DB]", engine.logs[1][1])

        engine._now = lambda: datetime.datetime(2026, 12, 17, 10, 0)
        engine._note_regime_trend_rules("KS")
        self.assertEqual(len(engine.logs), 3)

    def test_missing_keys_add_a_warning_line(self):
        engine = self._engine({k: v for k, v in RESEARCH.items() if k != "daytrade_regime_trend_exit_mode"})
        engine._note_regime_trend_rules("KS")
        self.assertEqual([level for level, _m, _k in engine.logs], ["info", "warning"])
        self.assertIn("청산 방식 vwap (지수 VWAP 복귀)[기본값]", engine.logs[0][1])
        self.assertEqual(engine.logs[1][1], "방향추세(국내) 핵심 설정 1개가 DB에 없어 코드 기본값으로 동작 중: "
                                            "daytrade_regime_trend_exit_mode=vwap (지수 VWAP 복귀)")

    def test_disabled_rule_or_a_failing_read_logs_nothing(self):
        engine = self._engine(dict(RESEARCH, daytrade_paper_regime_trend_enabled="false"))
        engine._note_regime_trend_rules("KS")
        self.assertEqual(engine.logs, [])
        engine = self._engine(RESEARCH)
        engine.regime_trend_rules_status = MagicMock(side_effect=RuntimeError("db"))
        engine._note_regime_trend_rules("KS")  # never raises into the auto cycle
        self.assertEqual(engine.logs, [])

    def test_live_needs_its_opt_in(self):
        with patch.object(daytrade_engine, "_PAPER_MODE", False):
            engine = self._engine(RESEARCH)
            self.assertFalse(engine.regime_trend_rules_status("KS")["enabled"])
            engine._note_regime_trend_rules("KS")
            self.assertEqual(engine.logs, [])
            engine.struct.configs["daytrade_live_regime_trend_enabled"] = "true"
            self.assertTrue(engine.regime_trend_rules_status("KS")["enabled"])

    # -- auto cycle
    def _cycle_engine(self, configs):
        engine = self._engine(configs)
        engine._hard_locked = lambda: False
        engine.auto_enabled = lambda market="KS": True
        engine._daytrade_market_open = lambda market="KS": True
        engine.daily_loss_status = lambda **kw: {}
        engine.shared_budget_status = lambda **kw: {}
        engine.portfolio_usage = lambda **kw: {}
        engine._with_regime_trend_candidates = lambda rows, payload, market="KS": rows
        engine._with_momentum_candidates = lambda rows, payload, market="KS": rows
        engine._without_paused_entries = lambda rows, market="KS": rows
        engine.auto_candidates = lambda **kw: {"effective_seed": 1000000.0, "remaining_seed_krw": 1000000.0,
                                               "candidates": [], "excluded_by_price": []}
        engine.execute_live = MagicMock(return_value={})
        return engine

    def test_auto_cycle_writes_the_rule_line_and_a_failure_changes_nothing(self):
        engine = self._cycle_engine({})
        first = engine.kr_auto_cycle(requested_seed=1000000)
        self.assertIn(("warning",), [(level,) for level, _m, _k in engine.logs])
        self.assertTrue(any(m.startswith("방향추세(국내) 적용 규칙") for _l, m, _k in engine.logs))

        broken = self._cycle_engine({})
        broken.regime_trend_rules_status = MagicMock(side_effect=RuntimeError("db"))
        second = broken.kr_auto_cycle(requested_seed=1000000)
        self.assertEqual(first["message"], second["message"])
        self.assertEqual(first["results"], second["results"])
        broken.execute_live.assert_not_called()

    def test_closed_market_cycle_does_not_log_the_rules(self):
        engine = self._cycle_engine(RESEARCH)
        engine._daytrade_market_open = lambda market="KS": False
        engine.kr_auto_cycle(requested_seed=1000000)
        self.assertFalse(any("적용 규칙" in m for _l, m, _k in engine.logs))


class DaytradePageRegimeRulesTests(unittest.TestCase):
    def _helper(self):
        tree = ast.parse((ROOT / "src/app/page.daytrade/api.py").read_text(encoding="utf-8-sig"))
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_regime_trend_rules")
        env = {}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "api.py", "exec"), env)
        return env["_regime_trend_rules"]

    def test_page_helper_returns_the_status_or_an_error(self):
        fn = self._helper()
        engine = MagicMock()
        engine.regime_trend_rules_status.return_value = {"rules": [], "missing_count": 0}
        self.assertEqual(fn(engine), {"rules": [], "missing_count": 0})
        engine.regime_trend_rules_status.assert_called_once_with("KS")
        engine.regime_trend_rules_status.side_effect = RuntimeError("boom")
        self.assertEqual(fn(engine), {"error": "boom"})

    def test_page_shows_the_rules_and_the_default_warning(self):
        api = (ROOT / "src/app/page.daytrade/api.py").read_text(encoding="utf-8")
        self.assertIn("regime_trend_rules=_regime_trend_rules(engine),", api)  # bootstrap
        self.assertIn('"regime_trend_rules": _regime_trend_rules(engine)', api)  # live_status
        view = (ROOT / "src/app/page.daytrade/view.pug").read_text(encoding="utf-8")
        self.assertIn("방향추세 적용 규칙", view)
        self.assertIn("기본값 사용 중", view)
        self.assertIn('regimeRules?.enabled && regimeRules?.missing_count > 0', view)
        ts = (ROOT / "src/app/page.daytrade/view.ts").read_text(encoding="utf-8")
        self.assertIn("this.regimeRules = data.regime_trend_rules", ts)


if __name__ == "__main__":
    unittest.main()
