"""Herramientas alrededor del bucle: reparto en paralelo, fusión de logs y panel de progreso."""

import json
import os
import unittest
from collections import Counter
from unittest import mock

import run_parallel as parallel
from lib import progress_monitor as monitor
from tests.support import TempDirTestCase


class ProjectDistributionTests(TempDirTestCase):
    PROJECTS = [f"p{i}" for i in range(7)]

    def setUp(self):
        super().setUp()
        for name in self.PROJECTS:
            (self.tmp / name).mkdir()
        (self.tmp / "README.txt").write_text("no es un proyecto", encoding="utf-8")
        patcher = mock.patch.object(parallel, "PROJECTS", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_project_goes_to_exactly_one_worker(self):
        for workers in (1, 2, 3, 7, 10):
            with self.subTest(workers=workers):
                groups = parallel.project_groups(workers)
                assigned = Counter(project for group in groups for project in group)
                self.assertEqual(assigned, Counter(self.PROJECTS))
                self.assertLessEqual(len(groups), workers)
                self.assertTrue(all(groups))


class MergeLogsTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        for name, value in {"DATA": self.tmp, "MAIN_LOG": self.tmp / "refactor_log.jsonl"}.items():
            patcher = mock.patch.object(parallel, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, entries):
        (self.tmp / name).write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")

    def test_worker_logs_are_appended_in_time_order_and_removed(self):
        self.write("refactor_log.jsonl", [{"id": "previa", "timestamp": "2026-01-01T00:00:00"}])
        self.write("refactor_log_w0.jsonl", [{"id": "b", "timestamp": "2026-01-02T00:00:02"}])
        self.write("refactor_log_w1.jsonl", [{"id": "a", "timestamp": "2026-01-02T00:00:01"},
                                             {"id": "c", "timestamp": "2026-01-02T00:00:03"}])
        self.assertEqual(parallel.merge_worker_logs(), 3)
        merged = [json.loads(line)["id"] for line in
                  (self.tmp / "refactor_log.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(merged, ["previa", "a", "b", "c"])
        self.assertEqual(list(self.tmp.glob("refactor_log_w*.jsonl")), [])

    def test_nothing_to_merge(self):
        self.assertEqual(parallel.merge_worker_logs(), 0)
        self.assertFalse((self.tmp / "refactor_log.jsonl").exists())


class ProgressMonitorTests(TempDirTestCase):
    def test_panel_is_opt_in(self):
        for value in ("", "0", "false", "no"):
            with self.subTest(SHOW_TERMINAL=value), \
                    mock.patch.dict(os.environ, {"SHOW_TERMINAL": value}), \
                    mock.patch.object(monitor.subprocess, "Popen") as popen:
                self.assertIsNone(monitor.maybe_launch_terminal(self.tmp, self.tmp / "log.jsonl"))
                popen.assert_not_called()

    def test_counts_log_lines_and_kept_refactors(self):
        log = self.tmp / "log.jsonl"
        log.write_text("\n".join(json.dumps(e) for e in [
            {"status": "kept"}, {"status": "keep_original"}, {"valid": True}, {"status": "kept"},
        ]), encoding="utf-8")
        self.assertEqual(monitor._read_counts(log), (4, 2))
        self.assertEqual(monitor._read_counts(self.tmp / "nope.jsonl"), (0, 0))


if __name__ == "__main__":
    unittest.main()
