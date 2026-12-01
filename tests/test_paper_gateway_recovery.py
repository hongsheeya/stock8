"""A torn PAPER gateway state file must not stop every KIS call, and a failed
cash read must be named as such instead of reading as "no free seed".

11-30 22:09 the PC went down mid-write and left the shared gateway state file
(%TEMP%/stock8-kis-rate-v1/<hash>.lock) as one space plus 65 NUL bytes.
json.loads failed before every PAPER request, so until the file was deleted by
hand on 12-01 10:3x no KIS call went out: the budget read as 0 and the cycle
said only "단타에 사용할 수 있는 여유 시드가 없습니다".
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_daytrade_engine_regressions import _engine_with_state
from test_kis_api_buying_power import kis_api

_CACHE = ("_trading_kis_balance_cache_v2", "_trading_kis_balance_cache_ts")


def _clear_cache():
    for key in _CACHE:
        if hasattr(sys, key):
            delattr(sys, key)


class GatewayStateTests(unittest.TestCase):
    def setUp(self):
        kis_api._GATEWAY_RESETS.clear()

    def test_nul_filled_file_resets_to_the_empty_state(self):
        state = kis_api._gateway_state(b"\x00" * 65, "p1")
        self.assertEqual(state, {"last": 0, "blocked_until": 0})
        self.assertEqual(kis_api._GATEWAY_RESETS.get("p1"), 1)

    def test_half_written_json_resets(self):
        self.assertEqual(kis_api._gateway_state(b'{"last": 17960', "p2"), {"last": 0, "blocked_until": 0})
        self.assertEqual(kis_api._gateway_state(b"[1, 2]", "p3"), {"last": 0, "blocked_until": 0})
        self.assertEqual(kis_api._GATEWAY_RESETS, {"p2": 1, "p3": 1})

    def test_valid_state_is_kept(self):
        with patch.object(kis_api.time, "time", return_value=1796040000.0):
            state = kis_api._gateway_state(b'{"last": 1796039998.9, "blocked_until": 1796040003.0}', "p4")
        self.assertEqual(state, {"last": 1796039998.9, "blocked_until": 1796040003.0})
        self.assertEqual(kis_api._GATEWAY_RESETS, {})

    def test_nul_inside_the_text_is_damage_not_glued_digits(self):
        # Removing the NUL would read 1764508145\x0012 as 176450814512 and
        # stall every call until that time, the same symptom as 11-30.
        raw = b' {"last": 0, "blocked_until": 1764508145\x0012}'
        self.assertEqual(kis_api._gateway_state(raw, "p7"), {"last": 0, "blocked_until": 0})
        self.assertEqual(kis_api._GATEWAY_RESETS.get("p7"), 1)

    def test_trailing_nul_padding_after_valid_json_is_ignored(self):
        with patch.object(kis_api.time, "time", return_value=2000.0):
            state = kis_api._gateway_state(b'{"last": 1999.0, "blocked_until": 0}' + b"\x00" * 8, "p8")
        self.assertEqual(state, {"last": 1999.0, "blocked_until": 0.0})
        self.assertEqual(kis_api._GATEWAY_RESETS, {})

    def test_future_or_infinite_values_cannot_stall_calls(self):
        with patch.object(kis_api.time, "time", return_value=1000.0):
            future = kis_api._gateway_state(b'{"last": 99999.0, "blocked_until": 5000.0}', "p9")
            infinite = kis_api._gateway_state(b'{"last": Infinity, "blocked_until": 1e999}', "p10")
        # last never ahead of now (clock set back); cooldown at most 10 s.
        self.assertEqual(future, {"last": 1000.0, "blocked_until": 1010.0})
        self.assertEqual(infinite, {"last": 0.0, "blocked_until": 0.0})

    def test_fresh_or_blank_file_is_not_reported(self):
        self.assertEqual(kis_api._gateway_state(b"", "p5"), {"last": 0, "blocked_until": 0})
        self.assertEqual(kis_api._gateway_state(b"   ", "p5"), {"last": 0, "blocked_until": 0})
        self.assertEqual(kis_api._GATEWAY_RESETS, {})

    def test_bad_field_types_become_zero(self):
        state = kis_api._gateway_state(b'{"last": "x", "blocked_until": null}', "p6")
        self.assertEqual(state, {"last": 0.0, "blocked_until": 0.0})

    def test_torn_file_is_rewritten_after_one_call(self):
        """The exact 11-30 file: the next call passes and leaves valid JSON."""
        with tempfile.TemporaryDirectory() as tmp:
            scope = "openapivts.koreainvestment.com|scope-under-test"
            folder = os.path.join(tmp, "stock8-kis-rate-v1")
            os.makedirs(folder)
            path = os.path.join(folder, hashlib.sha256(scope.encode()).hexdigest() + ".lock")
            with open(path, "wb") as handle:
                handle.write(b" " + b"\x00" * 65)
            with patch.object(kis_api.tempfile, "gettempdir", return_value=tmp):
                with kis_api._shared_paper_gateway(scope) as state:
                    self.assertEqual(state, {"last": 0, "blocked_until": 0})
                    state["last"] = 123.5
            with open(path, "rb") as handle:
                raw = handle.read()
            self.assertEqual(raw[:1], b" ")
            self.assertEqual(json.loads(raw[1:].decode()), {"last": 123.5, "blocked_until": 0})


class _Broker:
    def __init__(self, engine, power="ok", balance="ok"):
        api = engine.struct.kis_api
        self.power, self.balance = power, balance
        api.get_domestic_buying_power_info = self.buying_power
        api.get_domestic_balance = self.domestic
        api.get_balance = lambda: {"holdings": [], "cash_balance": 0, "total_eval": 0}
        api.get_present_balance = lambda: {}

    def buying_power(self, **_kwargs):
        if self.power == "raise":
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        if self.power == "not_ok":
            return {"ok": False, "message": "모의투자 장시작전 입니다."}
        return {"ok": True, "amount": 1000000, "source": "ord_psbl_cash"}

    def domestic(self):
        if self.balance == "raise":
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return {"holdings": [], "krw_balance": 1000000}


class CashReadTests(unittest.TestCase):
    def setUp(self):
        _clear_cache()
        self.addCleanup(_clear_cache)

    def _raw(self, **kwargs):
        engine, _ = _engine_with_state({}, [])
        del engine._fetch_kis_balance_raw
        _Broker(engine, **kwargs)
        return engine._fetch_kis_balance_raw()

    def test_both_reads_failing_is_named(self):
        raw = self._raw(power="raise", balance="raise")
        self.assertIs(raw["cash_ok"], False)
        self.assertEqual(raw["withdrawable_krw"], 0.0)
        self.assertIn("주문가능금액", raw["cash_error"])
        self.assertIn("국내 잔고", raw["cash_error"])

    def test_either_read_answering_is_ok(self):
        self.assertIs(self._raw(power="raise", balance="ok")["cash_ok"], True)
        _clear_cache()
        self.assertIs(self._raw(power="ok", balance="raise")["cash_ok"], True)
        _clear_cache()
        self.assertEqual(self._raw(power="ok", balance="ok")["cash_error"], "")

    def test_not_ok_answer_counts_as_a_failure_message(self):
        raw = self._raw(power="not_ok", balance="raise")
        self.assertIs(raw["cash_ok"], False)
        self.assertIn("장시작전", raw["cash_error"])

    def test_failed_cash_read_is_retried_after_15s(self):
        engine, _ = _engine_with_state({}, [])
        del engine._fetch_kis_balance_raw
        broker = _Broker(engine, power="raise", balance="raise")
        calls = []
        original = broker.buying_power
        engine.struct.kis_api.get_domestic_buying_power_info = lambda **kw: calls.append(1) or original(**kw)
        with patch("time.time", return_value=1000.0):
            engine._fetch_kis_balance_raw()
        with patch("time.time", return_value=1010.0):
            engine._fetch_kis_balance_raw()
        self.assertEqual(len(calls), 1)
        with patch("time.time", return_value=1016.0):
            engine._fetch_kis_balance_raw()
        self.assertEqual(len(calls), 2)


class CashBlockMessageTests(unittest.TestCase):
    def test_failed_read_is_logged_with_the_report_prefix(self):
        engine, _ = _engine_with_state({}, [])
        logs = []
        engine._append_runtime_log = lambda level, message, **kw: logs.append((level, message))
        message = engine._cash_read_block({"cash_ok": False, "cash_error": "주문가능금액: ValueError x"}, "KS")
        self.assertIn("잔고를 읽지 못해", message)
        self.assertEqual(logs[0][0], "warning")
        self.assertTrue(logs[0][1].startswith("단타 신규 진입 차단 (KS): 잔고 조회 실패"))

    def test_answered_or_old_payload_is_not_a_block(self):
        engine, _ = _engine_with_state({}, [])
        engine._append_runtime_log = lambda *a, **k: self.fail("no log expected")
        self.assertEqual(engine._cash_read_block({"cash_ok": True}, "KS"), "")
        self.assertEqual(engine._cash_read_block({}, "US"), "")
        self.assertEqual(engine._cash_read_block(None, "KS"), "")

    def test_error_text_hides_paths_and_account_like_digits(self):
        engine, _ = _engine_with_state({}, [])
        masked = engine._mask_cash_error(
            r"국내 잔고: PermissionError [Errno 13] C:\Users\someone\AppData\Local\Temp\stock8-kis-rate-v1\ab.lock CANO=12345678")
        self.assertNotIn("someone", masked)
        self.assertNotIn("12345678", masked)
        self.assertIn("<경로>", masked)


class CycleDecisionTests(unittest.TestCase):
    """The cash-read stop only renames the existing 'no seed' stop."""

    def _engine(self, payload):
        engine, _ = _engine_with_state({}, [])
        engine._hard_locked = lambda: False
        engine.auto_enabled = lambda market="KS": True
        engine._daytrade_market_open = lambda market="KS": True
        engine._us_market_open = lambda: True
        engine._us_premarket_open = lambda: False
        engine.auto_candidates = lambda **_kw: dict(payload)
        engine.shared_budget_status = lambda **_kw: {}
        engine.daily_loss_status = lambda **_kw: {}
        logs = []
        engine._append_runtime_log = lambda level, message, **kw: logs.append(message)

        def no_order(*_a, **_k):
            raise AssertionError("no order may be sent")
        engine.execute_live = no_order
        engine._submit_order = no_order
        return engine, logs

    def test_ks_failed_cash_read_with_zero_seed_sends_nothing(self):
        engine, logs = self._engine({"cash_ok": False, "cash_error": "주문가능금액: ValueError",
                                     "effective_seed": 0, "remaining_seed_krw": 0, "candidates": []})
        result = engine.kr_auto_cycle(requested_seed=5000000)
        self.assertIs(result["executed"], False)
        self.assertIn("잔고를 읽지 못해", result["message"])
        self.assertTrue(any(m.startswith("단타 신규 진입 차단 (KS): 잔고 조회 실패") for m in logs))

    def test_ks_answered_zero_seed_keeps_the_old_message(self):
        engine, _logs = self._engine({"cash_ok": True, "effective_seed": 0, "remaining_seed_krw": 0, "candidates": []})
        result = engine.kr_auto_cycle(requested_seed=5000000)
        self.assertEqual(result["message"], "단타에 사용할 수 있는 여유 시드가 없습니다.")

    def test_us_failed_krw_read_does_not_block_a_funded_cycle(self):
        engine, logs = self._engine({"cash_ok": False, "cash_error": "국내 잔고: ValueError",
                                     "effective_seed": 1000000, "remaining_seed_krw": 1000000, "candidates": []})
        result = engine.us_auto_cycle(requested_seed=1000000)
        self.assertNotIn("잔고를 읽지 못해", str(result.get("message", "")))
        self.assertFalse(any("잔고 조회 실패" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
