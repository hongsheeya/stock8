""""단타 신규 진입 차단" names what it blocks.

12-02: LIVE logged "단타 신규 진입 차단 (KS): ..." all day while 233740 was
bought and sold on the direction trend rule, and the daily report showed
"국내 단타 막힘". The recommendation gate empties only the recommended
scalping candidates; kr_auto_cycle adds the direction trend ETFs afterwards
(_with_regime_trend_candidates). The label now says so where that rule runs.
Text only: the daily report still counts the "단타 신규 진입 차단" prefix and
the decisions stay the same.
"""
import unittest
from unittest.mock import patch

from test_daytrade_engine_regressions import _engine_with_state, daytrade_engine
from test_ks_entry_gate_and_archive import ENGINE, SCENARIOS, _decision, _run_candidates

PREFIX = "단타 신규 진입 차단"   # daily_report.ENTRY_BLOCK_PREFIX
LIVE_TREND = {"daytrade_live_regime_trend_enabled": "true"}
QUALITY_REASON = "품질 기준 미달 (1순위 KH바텍 volume_breakout: 승률 25.00%, 거래빈도 1.75/day · 후보 2개 중 통과 0)"


def _with_configs(configs):
    return lambda engine: engine.struct.configs.update(configs)


def _block_logs(logs):
    return [message for _level, message, _meta in logs if message.startswith(PREFIX)]


class EntryGateScopeTests(unittest.TestCase):
    def setUp(self):
        ENGINE.DomesticDaytradeEngine._ENTRY_GATE_HISTORY_STATE.clear()

    def test_live_ks_with_the_trend_rule_says_it_is_separate(self):
        result, logs = _run_candidates(ENGINE, **SCENARIOS["quality"], prepare=_with_configs(LIVE_TREND))
        self.assertEqual(_block_logs(logs), [f"{PREFIX} (KS 일반 추천 · 방향 추세는 별도): {QUALITY_REASON}"])
        # Same decision as without the trend rule.
        ENGINE.DomesticDaytradeEngine._ENTRY_GATE_HISTORY_STATE.clear()
        plain, plain_logs = _run_candidates(ENGINE, **SCENARIOS["quality"])
        self.assertEqual(_decision(result), _decision(plain))
        self.assertEqual(_block_logs(plain_logs), [f"{PREFIX} (KS): {QUALITY_REASON}"])

    def test_every_gate_stage_carries_the_label(self):
        for name in ("all_locked", "non_live_strategy", "empty"):
            with self.subTest(name):
                ENGINE.DomesticDaytradeEngine._ENTRY_GATE_HISTORY_STATE.clear()
                _result, logs = _run_candidates(ENGINE, **SCENARIOS[name], prepare=_with_configs(LIVE_TREND))
                self.assertTrue(_block_logs(logs)[0].startswith(f"{PREFIX} (KS 일반 추천 · 방향 추세는 별도): "))

    def test_us_live_has_no_trend_rule(self):
        _result, logs = _run_candidates(ENGINE, **SCENARIOS["us_quality"], prepare=_with_configs(LIVE_TREND))
        self.assertTrue(_block_logs(logs)[0].startswith(f"{PREFIX} (US): 품질 기준 미달"))

    def test_scope_follows_where_the_trend_rule_runs(self):
        engine, _ = _engine_with_state({}, [])
        with patch.object(daytrade_engine, "_PAPER_MODE", False):
            self.assertEqual(engine._entry_gate_scope("KS"), "KS")
            self.assertEqual(engine._entry_gate_scope("US"), "US")
            engine.struct.configs.update(LIVE_TREND)
            self.assertEqual(engine._entry_gate_scope("KS"), "KS 일반 추천 · 방향 추세는 별도")
            self.assertEqual(engine._entry_gate_scope("US"), "US")          # US trend is PAPER only
        with patch.object(daytrade_engine, "_PAPER_MODE", True):
            self.assertEqual(engine._entry_gate_scope("KS"), "KS 일반 추천 · 방향 추세는 별도")
            self.assertEqual(engine._entry_gate_scope("US"), "US 일반 추천 · 방향 추세는 별도")
            engine.struct.configs["daytrade_us_entries_enabled"] = "false"  # us_auto_cycle adds no trend ETFs
            self.assertEqual(engine._entry_gate_scope("US"), "US")
            engine.struct.configs["daytrade_paper_regime_trend_enabled"] = "false"
            self.assertEqual(engine._entry_gate_scope("KS"), "KS")

    def test_a_failed_cash_read_still_blocks_everything(self):
        # It stops the cycle before any trend ETF is added: no "별도".
        engine, _ = _engine_with_state({}, [], configs=LIVE_TREND)
        logs = []
        engine._append_runtime_log = lambda level, message, **kw: logs.append(message)
        with patch.object(daytrade_engine, "_PAPER_MODE", False):
            engine._cash_read_block({"cash_ok": False, "cash_error": "timeout"}, "KS")
        self.assertEqual(logs, [f"{PREFIX} (KS): 잔고 조회 실패로 신규 진입 중단 (timeout)"])


if __name__ == "__main__":
    unittest.main()
