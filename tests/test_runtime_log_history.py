"""Runtime logs also go to a dated archive.

runtime_logs_ks.json keeps the last 300 entries (about 2.5 hours of a PAPER
session), so the direction-trend entries missed around 09:30 on 11-26 and
11-30 could not be traced on 12-01. Every entry now also goes to
runtime_log_history/<ks|us>-YYYY-MM-DD.jsonl (30 days by default). The archive
is logging only: dedup, the 300-entry file and the caller are unchanged, and
an archive failure never raises.
"""
import copy
import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_daytrade_engine_regressions import _engine_with_state, daytrade_engine

NOW = datetime.datetime(2026, 12, 1, 9, 30, 5)
ENGINE = daytrade_engine.DomesticDaytradeEngine


class _Fs:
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


class RuntimeLogHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="stock8-runtime-log-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        ENGINE._RUNTIME_LOG_HISTORY_STATE.clear()
        self.addCleanup(ENGINE._RUNTIME_LOG_HISTORY_STATE.clear)
        patcher = patch.object(daytrade_engine, "_PAPER_MODE", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine, _ = _engine_with_state({}, [])
        self.engine._now = lambda: NOW
        self.engine._timestamp = lambda: NOW.strftime("%Y-%m-%d %H:%M:%S")
        self.fs = _Fs(self.tmp)
        self.engine._fs = lambda: self.fs
        self.archive = os.path.join(self.tmp, daytrade_engine._DATA_ROOT, "runtime_log_history")

    def _lines(self, name):
        with open(os.path.join(self.archive, name), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_each_entry_is_archived_by_market_and_day(self):
        self.engine._append_runtime_log("info", "122630 실행 판단: HOLD · 방향 추세 진입 시간 외 (09:30~14:30)",
                                        symbol="122630", strategy_id="paper_regime_trend")
        self.engine._append_runtime_log("info", "국내 단타 자동순환 시작", meta={"candidate_count": 8})
        self.engine._append_runtime_log("info", "QLD 실행 판단: HOLD", symbol="QLD")
        ks = self._lines("ks-2026-12-01.jsonl")
        self.assertEqual([row["message"] for row in ks],
                         ["122630 실행 판단: HOLD · 방향 추세 진입 시간 외 (09:30~14:30)", "국내 단타 자동순환 시작"])
        self.assertEqual(ks[0]["strategy_id"], "paper_regime_trend")
        self.assertEqual(ks[1]["meta"], {"candidate_count": 8})
        self.assertEqual(ks[0]["timestamp"], "2026-12-01 09:30:05")
        self.assertEqual([row["message"] for row in self._lines("us-2026-12-01.jsonl")], ["QLD 실행 판단: HOLD"])
        # The 300-entry file is written exactly as before.
        ks_file = self.fs.files[f"{daytrade_engine._DATA_ROOT}/runtime_logs_ks.json"]
        self.assertEqual(ks_file, ks)

    def test_deduplicated_messages_are_not_archived_twice(self):
        for _ in range(3):
            self.engine._append_runtime_log("warning", "069500 라이브 분봉 fallback: x", symbol="069500", dedup_sec=600)
        self.assertEqual(len(self._lines("ks-2026-12-01.jsonl")), 1)

    def test_old_days_are_pruned_once_a_day(self):
        os.makedirs(self.archive)
        for name in ("ks-2026-10-31.jsonl", "us-2026-10-15.jsonl", "ks-2026-11-01.jsonl", "notes.txt", "ks-old.jsonl"):
            with open(os.path.join(self.archive, name), "w", encoding="utf-8") as handle:
                handle.write("{}\n")
        self.engine._append_runtime_log("info", "first")
        self.assertEqual(sorted(os.listdir(self.archive)),
                         ["ks-2026-11-01.jsonl", "ks-2026-12-01.jsonl", "ks-old.jsonl", "notes.txt"])
        with open(os.path.join(self.archive, "ks-2026-10-01.jsonl"), "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        self.engine._append_runtime_log("info", "second")
        self.assertIn("ks-2026-10-01.jsonl", os.listdir(self.archive))  # pruned once per day

    def test_retention_follows_the_config(self):
        self.engine.struct.configs["daytrade_runtime_log_history_days"] = "7"
        os.makedirs(self.archive)
        for name in ("ks-2026-11-23.jsonl", "ks-2026-11-24.jsonl"):
            with open(os.path.join(self.archive, name), "w", encoding="utf-8") as handle:
                handle.write("{}\n")
        self.engine._append_runtime_log("info", "x")
        self.assertEqual(sorted(os.listdir(self.archive)), ["ks-2026-11-24.jsonl", "ks-2026-12-01.jsonl"])

    def test_an_archive_failure_never_reaches_the_caller(self):
        self.fs.abspath = MagicMock(side_effect=OSError("disk full"))
        stderr = io.StringIO()
        with patch.object(daytrade_engine.sys, "stderr", stderr):
            self.engine._append_runtime_log("info", "a")
            self.engine._append_runtime_log("info", "b")
        self.assertEqual([row["message"] for row in self.fs.files[f"{daytrade_engine._DATA_ROOT}/runtime_logs_ks.json"]],
                         ["a", "b"])
        self.assertEqual(stderr.getvalue().count("실행 로그 보관 실패"), 1)  # reported once

    def test_a_failure_after_a_recovery_is_reported_again(self):
        real_abspath = self.fs.abspath
        stderr = io.StringIO()
        with patch.object(daytrade_engine.sys, "stderr", stderr):
            self.fs.abspath = MagicMock(side_effect=OSError("disk full"))
            self.engine._append_runtime_log("info", "a")
            self.fs.abspath = real_abspath
            self.engine._append_runtime_log("info", "b")
            self.fs.abspath = MagicMock(side_effect=OSError("disk full"))
            self.engine._append_runtime_log("info", "c")
        self.assertEqual(stderr.getvalue().count("실행 로그 보관 실패"), 2)
        self.assertEqual([row["message"] for row in self._lines("ks-2026-12-01.jsonl")], ["b"])

    def test_a_full_market_file_is_reported_once_while_the_other_market_writes(self):
        os.makedirs(self.archive)
        with open(os.path.join(self.archive, "ks-2026-12-01.jsonl"), "w", encoding="utf-8") as handle:
            handle.write("x" * 10_000)
        stderr = io.StringIO()
        with patch.object(ENGINE, "_RUNTIME_LOG_HISTORY_MAX_FILE_BYTES", 10_000), \
                patch.object(daytrade_engine.sys, "stderr", stderr):
            for index in range(3):
                self.engine._append_runtime_log("info", f"ks {index}")
                self.engine._append_runtime_log("info", f"QLD {index}", symbol="QLD")
        self.assertEqual(stderr.getvalue().count("실행 로그 보관 실패"), 1)
        self.assertEqual(len(self._lines("us-2026-12-01.jsonl")), 3)

    def test_a_file_that_cannot_be_removed_does_not_rescan_every_entry(self):
        os.makedirs(self.archive)
        for name in ("ks-2026-10-01.jsonl", "ks-2026-10-02.jsonl"):
            with open(os.path.join(self.archive, name), "w", encoding="utf-8") as handle:
                handle.write("{}\n")
        real_remove = os.remove

        def remove(path):
            if os.path.basename(path) == "ks-2026-10-01.jsonl":
                raise PermissionError("in use")
            real_remove(path)

        listdir = MagicMock(side_effect=os.listdir)
        with patch.object(daytrade_engine.os, "remove", side_effect=remove), \
                patch.object(daytrade_engine.os, "listdir", listdir):
            self.engine._append_runtime_log("info", "a")
            self.engine._append_runtime_log("info", "b")
        self.assertEqual(listdir.call_count, 1)
        self.assertEqual(sorted(os.listdir(self.archive)), ["ks-2026-10-01.jsonl", "ks-2026-12-01.jsonl"])

    def test_a_full_day_file_stops_archiving_without_raising(self):
        os.makedirs(self.archive)
        path = os.path.join(self.archive, "ks-2026-12-01.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x" * 64)
        with patch.object(ENGINE, "_RUNTIME_LOG_HISTORY_MAX_FILE_BYTES", 64), \
                patch.object(daytrade_engine.sys, "stderr", io.StringIO()):
            self.engine._append_runtime_log("info", "over the cap")
        self.assertEqual(os.path.getsize(path), 64)
        self.assertEqual(self.fs.files[f"{daytrade_engine._DATA_ROOT}/runtime_logs_ks.json"][-1]["message"], "over the cap")


if __name__ == "__main__":
    unittest.main()
