"""Scripts de datos: detección (main.py) -> agregado -> dataset clasificado, y dataset
de entrenamiento a partir del log del bucle."""

import contextlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

import data.aggregate_method_data as aggregate
import data.build_refactor_dataset as training
import main as detection
import metrics_classifier as classifier
from lib.techniques import TARGETS
from tests.support import (FIXTURES, JAR, TempDirTestCase, captured_output, requires_java,
                           rmtree)


@requires_java
class DetectionPipelineTests(unittest.TestCase):
    """De proyectos Java a un dataset clasificado, con el analizador real (una sola pasada
    compartida por todos los tests de la clase)."""

    THRESHOLD = 5

    @classmethod
    def setUpClass(cls):
        tmp = Path(tempfile.mkdtemp(prefix="tfm_pipeline_"))
        cls.addClassCleanup(rmtree, tmp)
        projects, cls.data, cls.output = tmp / "projects", tmp / "data", tmp / "output"
        shutil.copytree(FIXTURES / "scan_project", projects / "alpha")
        shutil.copytree(FIXTURES / "metrics_project", projects / "beta")
        (projects / "empty").mkdir()
        broken = projects / "alpha" / "src" / "main" / "java" / "Broken.java"
        broken.write_text("class Broken { void m( {", encoding="utf-8")
        with contextlib.ExitStack() as stack:
            # Los tres scripts comparten la configuración: basta con las variables de entorno
            stack.enter_context(mock.patch.dict("os.environ", {
                "PROJECTS_DIR": str(projects), "DATA_DIR": str(cls.data),
                "CC_THRESHOLD": str(cls.THRESHOLD),
                "CLASSIFIED_DATASET": str(cls.output / "aggregated_method_data_metrics_labels.csv")}))
            cls.log = stack.enter_context(captured_output())
            detection.main()
            aggregate.main()
            classifier.main()

    def test_one_csv_per_project_with_complex_methods(self):
        csvs = sorted(p.name for p in self.data.glob("final_methods_dataset_*.csv"))
        self.assertEqual(csvs, ["final_methods_dataset_alpha.csv", "final_methods_dataset_beta.csv"])
        alpha = pd.read_csv(self.data / "final_methods_dataset_alpha.csv")
        self.assertEqual(list(alpha["method_name"]), ["veryComplex"])

    def test_files_that_cannot_be_analyzed_are_reported(self):
        self.assertRegex(self.log.getvalue(), r"\d+ ficheros analizados, 1 con error")
        self.assertIn("src/main/java/Broken.java", self.log.getvalue())
        errors = pd.read_csv(self.data / "scan_errors.csv")
        self.assertEqual(errors[["project", "file"]].values.tolist(),
                         [["alpha", "src/main/java/Broken.java"]])

    def test_only_methods_above_the_threshold_are_kept(self):
        aggregated = pd.read_csv(self.data / "aggregated_method_data.csv")
        self.assertTrue((aggregated["cognitive_complexity"] > self.THRESHOLD).all())
        self.assertGreater(len(aggregated), 1)

    def test_aggregate_tags_each_method_with_its_project(self):
        aggregated = pd.read_csv(self.data / "aggregated_method_data.csv")
        per_project = {name: len(pd.read_csv(self.data / f"final_methods_dataset_{name}.csv"))
                       for name in ("alpha", "beta")}
        self.assertEqual(aggregated["project"].value_counts().to_dict(), per_project)

    def test_classified_dataset_keeps_every_method_and_adds_recommendations(self):
        aggregated = pd.read_csv(self.data / "aggregated_method_data.csv")
        classified = pd.read_csv(self.output / "aggregated_method_data_metrics_labels.csv")
        self.assertEqual(len(classified), len(aggregated))
        self.assertTrue(set(aggregated.columns) <= set(classified.columns))
        self.assertTrue(set(TARGETS) <= set(classified.columns))
        self.assertLessEqual(classified[TARGETS].sum(axis=1).max(), 2)
        self.assertTrue(classified[TARGETS].isin([0, 1]).all().all())


class TrainingDatasetTests(TempDirTestCase):
    """data/build_refactor_dataset.py: una fila por método y, como mucho, la técnica aplicada."""

    def build(self, log_entries, methods_by_project):
        for project, rows in methods_by_project.items():
            pd.DataFrame(rows).to_csv(self.tmp / f"final_methods_dataset_{project}.csv", index=False)
        log = self.tmp / "log.jsonl"
        log.write_text("\n".join(json.dumps(e) for e in log_entries) + "\n", encoding="utf-8")
        out = self.tmp / "training.csv"
        argv = ["build_refactor_dataset.py", "--log", str(log), "--out", str(out)]
        with mock.patch.dict("os.environ", {"DATA_DIR": str(self.tmp)}), \
                mock.patch.object(sys, "argv", argv), captured_output():
            training.main()
        return pd.read_csv(out)

    def test_marks_only_the_technique_that_was_applied(self):
        methods = {"p": [{"file": "A.java", "method_start_line": 10},
                         {"file": "A.java", "method_start_line": 20},
                         {"file": "B.java", "method_start_line": 5}]}
        log = [
            {"project": "p", "file": "A.java", "start_line": 10, "status": "kept",
             "technique": "refactor_lambda_map"},
            {"project": "p", "file": "A.java", "start_line": 20, "status": "keep_original"},
            {"project": "p", "file": "B.java", "start_line": 5, "technique": "refactor_lambda_reduce",
             "valid": True, "kept": False},
        ]
        dataset = self.build(log, methods)
        self.assertEqual(len(dataset), 3)
        labels = dataset.set_index(["file", "method_start_line"])[TARGETS].sum(axis=1).to_dict()
        self.assertEqual(labels, {("A.java", 10): 1, ("A.java", 20): 0, ("B.java", 5): 0})
        self.assertEqual(dataset.loc[0, "refactor_lambda_map"], 1)

    def test_dry_runs_are_not_results(self):
        methods = {"p": [{"file": "A.java", "method_start_line": 10},
                         {"file": "A.java", "method_start_line": 20}]}
        entry = {"project": "p", "file": "A.java", "technique": "refactor_lambda_map"}
        log = [{**entry, "start_line": 10, "status": "kept_dry_run", "dry_run": True},
               {**entry, "start_line": 20, "status": "kept", "decision": "kept(dry-run)"}]  # v1
        self.assertEqual(int(self.build(log, methods)[TARGETS].sum().sum()), 0)

    def test_a_baseline_log_has_no_labels_to_learn(self):
        log = [{"event": "run_config", "strategy": "baseline"},
               {"event": "decision", "project": "p", "file": "A.java", "start_line": 10, "status": "kept",
                "technique": "alternative_1"}]
        with self.assertRaisesRegex(SystemExit, "baseline"):
            self.build(log, {"p": [{"file": "A.java", "method_start_line": 10}]})

    def test_at_most_one_technique_per_method(self):
        methods = {"p": [{"file": "A.java", "method_start_line": 10}]}
        log = [{"project": "p", "file": "A.java", "start_line": 10, "status": "kept",
                "technique": technique} for technique in ("refactor_lambda_map", "refactor_extract_method")]
        dataset = self.build(log, methods)
        self.assertEqual(int(dataset[TARGETS].sum(axis=1).max()), 1)

    def test_every_project_and_method_is_present_once(self):
        methods = {"p": [{"file": "A.java", "method_start_line": 10},
                         {"file": "A.java", "method_start_line": 10}],
                   "q": [{"file": "C.java", "method_start_line": 3}]}
        dataset = self.build([], methods)
        self.assertEqual(sorted(zip(dataset["project"], dataset["file"])),
                         [("p", "A.java"), ("q", "C.java")])


if __name__ == "__main__":
    unittest.main()
