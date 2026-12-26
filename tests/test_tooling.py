"""Herramientas alrededor del bucle: reparto en paralelo, fusión de logs y panel de progreso."""

import json
import os
import sys
import unittest
from collections import Counter
from unittest import mock

import run_parallel as parallel
from lib import progress_monitor as monitor
from lib import refactor_log
from tests.support import TempDirTestCase, captured_output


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

    def test_only_the_selected_projects_are_split(self):
        first, third = self.PROJECTS[0], self.PROJECTS[2]   # con 2 workers caían en el mismo
        self.assertEqual(parallel.project_groups(2, {first, third}), [[first], [third]])
        self.assertEqual(parallel.project_groups(2, {"no existe"}), [])

    def test_the_work_is_balanced_by_labelled_methods(self):
        a, b, c, d = self.PROJECTS[:4]
        weights = {a: 100, b: 90, c: 20, d: 5}
        groups = parallel.project_groups(2, {a, b, c, d}, weights)
        self.assertEqual(sorted(sum(weights[p] for p in g) for g in groups), [105, 110])

    def test_the_work_of_a_project_are_its_methods_with_a_technique(self):
        dataset = self.tmp / "classified.csv"
        with mock.patch.object(parallel, "CLASSIFIED_DATASET", dataset):
            self.assertEqual(parallel.labelled_methods(), {})
            dataset.write_text("project,file,refactor_extract_method,refactor_lambda_map\n"
                               "a,A.java,1,1\na,B.java,0,0\nb,C.java,0,1\na,D.java,1,0\n",
                               encoding="utf-8")
            self.assertEqual(parallel.labelled_methods(), {"a": 2, "b": 1})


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

    def test_each_run_merges_only_its_own_workers(self):
        self.write("refactor_log_w0.jsonl", [{"id": "por defecto"}])
        self.write("refactor_log_lambda_1_w0.jsonl", [{"id": "lambda"}])
        main_log = refactor_log.log_path(self.tmp, "lambda_1")
        self.assertEqual(parallel.merge_worker_logs(main_log), 1)
        self.assertEqual(json.loads(main_log.read_text(encoding="utf-8")), {"id": "lambda"})
        self.assertTrue((self.tmp / "refactor_log_w0.jsonl").exists())
        self.assertEqual(parallel.merge_worker_logs(), 1)
        self.assertTrue(main_log.exists())

    def test_nothing_to_merge(self):
        self.assertEqual(parallel.merge_worker_logs(), 0)
        self.assertFalse((self.tmp / "refactor_log.jsonl").exists())


class LauncherTests(TempDirTestCase):
    """main(): qué se lanza en cada worker, sin arrancar el bucle."""

    def setUp(self):
        super().setUp()
        for name in ("a", "b"):
            (self.tmp / "projects" / name).mkdir(parents=True)
        (self.tmp / "data").mkdir()
        for name, value in {"DATA": self.tmp / "data", "PROJECTS": self.tmp / "projects",
                            "CLASSIFIED_DATASET": self.tmp / "classified.csv",
                            "MAIN_LOG": self.tmp / "data" / "refactor_log.jsonl"}.items():
            patcher = mock.patch.object(parallel, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def launch(self, *args) -> list[list[str]]:
        with mock.patch.object(sys, "argv", ["run_parallel.py", *args]), \
                mock.patch.object(parallel.ast_analyzer, "check_requirements"), \
                mock.patch.object(parallel, "launch_worker") as launch, captured_output():
            launch.return_value.returncode = 0
            parallel.main()
        return [call.args[0] for call in launch.call_args_list]

    @staticmethod
    def option(cmd, name):
        return cmd[cmd.index(name) + 1]

    def test_workers_share_the_run_id_and_have_their_own_log(self):
        commands = self.launch("-n", "2", "--run-id", "lambda_0")
        self.assertEqual([self.option(c, "--project") for c in commands], ["a", "b"])
        self.assertEqual({self.option(c, "--run-id") for c in commands}, {"lambda_0"})
        self.assertEqual({self.option(c, "--resume") for c in commands},
                         {str(self.tmp / "data" / "refactor_log_lambda_0.jsonl")})
        self.assertEqual([os.path.basename(self.option(c, "--log")) for c in commands],
                         ["refactor_log_lambda_0_w0.jsonl", "refactor_log_lambda_0_w1.jsonl"])

    def test_another_configuration_stops_before_deleting_or_launching(self):
        log = self.tmp / "data" / "refactor_log.jsonl"
        log.write_text("".join(json.dumps(e) + "\n" for e in [
            {"event": "run_config", "cyclo_penalty": 99.0},
            {"event": "decision", "project": "a", "status": "kept"},
            {"event": "decision", "project": "b", "status": "kept"}]), encoding="utf-8")
        before = log.read_text(encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.launch("--fresh", "--projects", "a")
        self.assertEqual(log.read_text(encoding="utf-8"), before)
        self.assertEqual(len(self.launch("--fresh")), 2)
        self.assertFalse(log.exists())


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
