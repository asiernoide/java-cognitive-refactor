"""Comparación de recomendadores con el etiquetado original (precisión, recall y F1)."""

import random
import unittest

import pandas as pd
from sklearn.metrics import accuracy_score, precision_recall_fscore_support

import compare_labelers
from lib import label_metrics
from lib.techniques import TARGETS
from tests.support import TempDirTestCase, captured_output
from tests.test_classifier import METRICS


def labels(rng, size, probability):
    return pd.DataFrame([[int(rng.random() < probability) for _ in TARGETS] for _ in range(size)],
                        columns=TARGETS)


def reference_frame(size=200, seed=1):
    """Métodos con métricas al azar, etiquetas originales y las de la primera versión."""
    rng = random.Random(seed)
    frame = pd.DataFrame([{m: rng.choice([0, 0, 1, 3, 10, 50, 90]) for m in METRICS} for _ in range(size)])
    frame.insert(0, "file", [f"F{i}.java" for i in range(size)])
    frame["method_start_line"] = range(size)
    original = compare_labelers.recommend(frame)
    flipped = original.where(labels(rng, size, 0.1) == 0, 1 - original)   # 10 % de discrepancias
    return pd.concat([frame, flipped, original.add_suffix("_metrics")], axis=1)


class LabelMetricsTests(unittest.TestCase):
    def test_matches_scikit_learn(self):
        rng = random.Random(7)
        for probability in (0.0, 0.1, 0.5):
            reference, predicted = labels(rng, 60, probability), labels(rng, 60, 0.3)
            result = label_metrics.compare(reference, predicted)
            for average, rows in ((None, slice(0, 5)), ("micro", "micro"), ("macro", "macro")):
                expected = precision_recall_fscore_support(reference, predicted, average=average,
                                                           zero_division=0)
                for name, values in zip(("precision", "recall", "f1"), expected):
                    actual = result[name].iloc[rows] if average is None else [result.loc[rows, name]]
                    values = values if average is None else [values]
                    with self.subTest(p=probability, average=average, metric=name):
                        for a, b in zip(actual, values, strict=True):
                            self.assertAlmostEqual(a, b)
            self.assertAlmostEqual(label_metrics.exact_match(reference, predicted),
                                   100 * accuracy_score(reference, predicted))


class CompareLabelersTests(TempDirTestCase):
    def run_script(self, frame, *args):
        path, out = self.tmp / "ref.csv", self.tmp / "out.txt"
        frame.to_csv(path, index=False)
        with captured_output() as self.output:
            compare_labelers.main([str(path), "--out", str(out), *args])
        return out.read_text(encoding="utf-8")

    def test_compares_the_recommenders_on_the_same_rows(self):
        text = self.run_script(reference_frame(), "--format", "csv")
        header, *rows = [line.split(",") for line in text.splitlines()]
        self.assertEqual(header[2::4], ["Primera versión: etiquetas", "Recomendador: etiquetas"])
        for row in rows:                      # en estos datos las dos versiones recomiendan lo mismo
            self.assertEqual(row[2:6], row[6:10])
        self.assertIn("200 métodos evaluados de 200", self.output.getvalue())

    def test_random_forest_is_evaluated_only_on_unseen_methods(self):
        frame = reference_frame(size=989)
        text = self.run_script(frame, "--random-forest", "--format", "latex")
        self.assertIn("248 métodos evaluados de 989", self.output.getvalue())   # el reparto de la memoria
        self.assertIn("Random Forest: etiquetas", text)
        self.assertEqual(text, self.run_script(frame, "--random-forest", "--format", "latex"))

    def test_the_forest_never_sees_labels_or_identifiers(self):
        self.assertEqual(set(compare_labelers.features(reference_frame(size=5))), set(METRICS))

    def test_requires_the_original_labels(self):
        with self.assertRaisesRegex(SystemExit, "refactor_lambda_map"):
            self.run_script(reference_frame().drop(columns="refactor_lambda_map"))


if __name__ == "__main__":
    unittest.main()
