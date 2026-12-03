"""Quality issues: an undefined profit factor is not "0.00".

12-02: the KS quality guard read "검증 손익비 0.00" although the validation
sells had no loss at all. _summarize_backtest stores an undefined profit
factor (no losing sell) as 0 with profit_factor_defined=False; the gate still
fails it (0 < floor) and that stays as it is. Only the text changes.
"""
import unittest

from test_daytrade_recommendation_cache import _FsStub, _StructStub, daytrade


def _service():
    service = daytrade.Daytrade(_StructStub())
    service._fs = lambda: _FsStub(None)
    return service


def _sell(pnl):
    return {"side": "SELL", "pnl": pnl}


class ProfitFactorIssueTextTests(unittest.TestCase):
    def setUp(self):
        self.service = _service()

    def text(self, summary, label="검증 손익비", no_trade="검증 거래 없음"):
        return self.service._profit_factor_issue(summary, label, no_trade)

    def test_defined_profit_factor_keeps_its_number(self):
        self.assertEqual(self.text({"profit_factor": 0.734, "profit_factor_defined": True, "sell_event_count": 5}),
                         "검증 손익비 0.73")
        # All losses: defined and really 0.
        self.assertEqual(self.text({"profit_factor": 0, "profit_factor_defined": True, "sell_event_count": 2}),
                         "검증 손익비 0.00")

    def test_undefined_profit_factor_says_why(self):
        self.assertEqual(self.text({"profit_factor": 0, "profit_factor_defined": False, "sell_event_count": 3}),
                         "검증 손익비 산출 불가(무손실 3건)")
        self.assertEqual(self.text({"profit_factor": 0, "profit_factor_defined": False, "sell_event_count": 0}),
                         "검증 거래 없음")
        self.assertEqual(self.text({"profit_factor": 0, "profit_factor_defined": False, "sell_event_count": 2},
                                   "손익비", "학습 거래 없음"), "손익비 산출 불가(무손실 2건)")
        self.assertEqual(self.text({"profit_factor_defined": False}, "손익비", "학습 거래 없음"), "학습 거래 없음")

    def test_summaries_without_the_flag_keep_the_old_text(self):
        self.assertEqual(self.text({"profit_factor": 0}), "검증 손익비 0.00")
        self.assertEqual(self.text({}), "검증 손익비 0.00")
        self.assertEqual(self.text(None), "검증 손익비 0.00")

    def test_summarize_backtest_flags_feed_the_text(self):
        service = self.service
        no_loss = [{"net_profit": 12_000, "trade_count": 2, "gross_profit": 12_000, "gross_loss": 0,
                    "trades": [{"side": "BUY"}, _sell(12_000)]},
                   {"net_profit": 0, "trade_count": 2, "gross_profit": 0, "gross_loss": 0,
                    "trades": [{"side": "BUY"}, _sell(0)]}]
        summary = service._summarize_backtest(no_loss, 5_000_000, "TEST", "KS", "10d", "5m", {}, "vrev")["summary"]
        self.assertFalse(summary["profit_factor_defined"])
        self.assertEqual(summary["profit_factor"], 0)
        self.assertEqual(self.text(summary), "검증 손익비 산출 불가(무손실 2건)")
        empty = service._summarize_backtest([{"net_profit": 0, "trade_count": 0, "trades": []}],
                                            5_000_000, "TEST", "KS", "10d", "5m", {}, "vrev")["summary"]
        self.assertEqual(self.text(empty), "검증 거래 없음")
        lossy = no_loss + [{"net_profit": -6_000, "trade_count": 2, "gross_profit": 0, "gross_loss": -6_000,
                            "trades": [{"side": "BUY"}, _sell(-6_000)]}]
        summary = service._summarize_backtest(lossy, 5_000_000, "TEST", "KS", "10d", "5m", {}, "vrev")["summary"]
        self.assertTrue(summary["profit_factor_defined"])
        self.assertEqual(self.text(summary), "검증 손익비 2.00")


class QualityGateTextTests(unittest.TestCase):
    """auto_train: the issue text changes, the verdict does not."""

    def _train(self, market, validation, training=None):
        service = _service()
        symbol = "035420" if market == "KS" else "TQQQ"
        service.candidate_universe = lambda market="KS": [{"symbol": symbol, "market": market, "name": symbol}]
        service.recommendation_training_defaults = lambda: {
            "period": "10d", "interval": "5m", "min_session_count": 3, "min_validation_sessions": 2,
            "min_success_rate": 35, "min_avg_total_return": 0,
        }
        sessions = [{"bars": [{"close": 100}], "prev_close": 100, "date": f"2026-11-{20 + idx:02d}"} for idx in range(6)]
        service._prepare_dataset = lambda *args, **kwargs: sessions
        service._volatility_from_sessions = lambda _sessions: {
            "avg_day_range_pct": 2.0, "avg_intraday_move_pct": 3.1, "avg_turnover_krw": 180_000_000,
            "liquidity_score": 1.1, "tradability_score": 7.4, "fee_buffer_ok": True, "last_price": 100,
        }
        summary = training or {"total_return": 10.0, "win_rate": 61.0, "max_drawdown": 2.5, "avg_trades": 5.2,
                               "profit_factor": 1.7, "profit_factor_defined": True, "sell_event_count": 26,
                               "avg_profit": 60_000, "score": 8.5}
        service._optimize_payload = lambda *args, **kwargs: {"best": {
            "summary": summary,
            "validation": {"robustness_score": 5.1, "overfit_gap": 3.5, "validation": validation,
                           "graph_validation": {"stability_score": 2.0, "holdout_avg_return": 1.5,
                                                "negative_fold_ratio": 0.0, "return_swing_pct": 1.0}},
            "selection_score": 6.2, "profile": {}}}
        service._trend_alignment_snapshot = lambda *args, **kwargs: {"trend_alignment_score": 0.6}
        service._min_trend_alignment_score = lambda *args, **kwargs: 0.0
        service._save_profile_book_entries = lambda *args, **kwargs: None
        service._save_recommendation = lambda *args, **kwargs: None
        service._write_training_artifacts = lambda *args, **kwargs: None
        return service.auto_train(seed=3_000_000, requested_seed=3_000_000, market=market)

    @staticmethod
    def _validation(**extra):
        row = {"total_return": 3.2, "win_rate": 100.0, "avg_trades": 4.1, "avg_profit": 40_000,
               "profit_factor": 0, "profit_factor_defined": False, "sell_event_count": 4}
        row.update(extra)
        return row

    def test_ks_no_loss_validation_is_still_rejected_with_a_clear_reason(self):
        result = self._train("KS", self._validation())
        row = result["leaderboard"][0]
        self.assertFalse(row["trade_ready"])                     # the verdict stays
        self.assertIn("검증 손익비 산출 불가(무손실 4건)", row["quality_issues"])
        self.assertNotIn("검증 손익비 0.00", row["quality_issues"])
        self.assertTrue(result["quality_guard"]["block_new_entries"])
        self.assertIn("검증 손익비 산출 불가(무손실 4건)", result["quality_guard"]["issues"])

    def test_ks_validation_without_trades(self):
        row = self._train("KS", self._validation(sell_event_count=0, avg_trades=0))["leaderboard"][0]
        self.assertFalse(row["trade_ready"])
        self.assertIn("검증 거래 없음", row["quality_issues"])

    def test_ks_training_period_uses_the_same_wording(self):
        training = {"total_return": 10.0, "win_rate": 61.0, "max_drawdown": 2.5, "avg_trades": 5.2,
                    "profit_factor": 0, "profit_factor_defined": False, "sell_event_count": 9,
                    "avg_profit": 60_000, "score": 8.5}
        row = self._train("KS", self._validation(profit_factor=1.8, profit_factor_defined=True), training)["leaderboard"][0]
        self.assertFalse(row["trade_ready"])
        self.assertIn("손익비 산출 불가(무손실 9건)", row["quality_issues"])
        self.assertFalse(any(issue.startswith("검증 손익비") for issue in row["quality_issues"]))

    def test_us_uses_the_same_wording(self):
        row = self._train("US", self._validation())["leaderboard"][0]
        self.assertFalse(row["trade_ready"])
        self.assertIn("검증 손익비 산출 불가(무손실 4건)", row["quality_issues"])

    def test_a_defined_low_profit_factor_reads_as_before(self):
        row = self._train("KS", self._validation(profit_factor=0.82, profit_factor_defined=True))["leaderboard"][0]
        self.assertFalse(row["trade_ready"])
        self.assertIn("검증 손익비 0.82", row["quality_issues"])


if __name__ == "__main__":
    unittest.main()
