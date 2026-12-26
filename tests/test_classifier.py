"""Clasificador determinista: reglas de docs/labeler-script.md e invariantes de su salida."""

import itertools
import random
import unittest
from unittest import mock

import pandas as pd

import metrics_classifier as mc
from lib.techniques import TARGETS
from tests.support import TempDirTestCase, captured_output

EXTRACT = "refactor_extract_method"

# Técnica de patrón directo -> métrica que la activa cuando es > 0.
PATTERN_RULES = {
    "refactor_collapse_ifs_with_and": "nested_if_chains",
    "refactor_lambda_map": "map_candidate_loops",
    "refactor_lambda_filter_map": "filter_map_candidate_loops",
    "refactor_lambda_reduce": "reduce_candidate_loops",
}

# Las cuatro condiciones de Extract Method (se activa con al menos dos).
EXTRACT_CONDITIONS = {
    "grande y denso": dict(loc=80, statement_count=40),
    "muchas ramas": dict(branch_count=8),
    "anidamiento profundo": dict(max_if_nesting=3),
    "varios bucles": dict(foreach_count=2, statement_count=20),
}

METRICS = ["loc", "statement_count", "branch_count", "max_if_nesting",
           "nested_if_chains_with_else", "foreach_count", *PATTERN_RULES.values()]


def metrics(**values):
    row = dict.fromkeys(METRICS, 0)
    for key, value in values.items():
        row[key] = max(row[key], value)
    return pd.Series(row)


def recommended(**values) -> set:
    labels = mc.classify_from_metrics(metrics(**values))
    return {technique for technique, flag in labels.items() if flag == 1}


def extract_conditions_met(row) -> int:
    """La heurística documentada, escrita de forma independiente como oráculo."""
    return sum([
        row["loc"] >= 80 and row["statement_count"] >= 40,
        row["branch_count"] >= 8,
        row["nested_if_chains_with_else"] >= 2 or row["max_if_nesting"] >= 3,
        row["foreach_count"] >= 2 and row["statement_count"] >= 20,
    ])


class RuleTests(unittest.TestCase):
    def test_each_pattern_activates_its_technique(self):
        for technique, metric in PATTERN_RULES.items():
            with self.subTest(technique=technique):
                self.assertEqual(recommended(**{metric: 1}), {technique})

    def test_no_signal_no_recommendation(self):
        self.assertEqual(recommended(), set())

    def test_extract_needs_two_of_its_four_conditions(self):
        for name, condition in EXTRACT_CONDITIONS.items():
            with self.subTest(only=name):
                self.assertNotIn(EXTRACT, recommended(**condition))
        for (a, first), (b, second) in itertools.combinations(EXTRACT_CONDITIONS.items(), 2):
            with self.subTest(pair=(a, b)):
                combined = {**first}
                for key, value in second.items():
                    combined[key] = max(combined.get(key, 0), value)
                self.assertIn(EXTRACT, recommended(**combined))

    def test_extract_thresholds_are_exact(self):
        # Cada caso: una condición justo por debajo de su umbral + otra que sí se cumple.
        cases = [
            (dict(loc=79, statement_count=40), dict(branch_count=8)),
            (dict(loc=80, statement_count=39), dict(branch_count=8)),
            (dict(branch_count=7), dict(max_if_nesting=3)),
            (dict(max_if_nesting=2), dict(branch_count=8)),
            (dict(nested_if_chains_with_else=1), dict(branch_count=8)),
            (dict(foreach_count=1, statement_count=20), dict(branch_count=8)),
            (dict(foreach_count=2, statement_count=19), dict(branch_count=8)),
        ]
        for below, other in cases:
            with self.subTest(below=below):
                self.assertNotIn(EXTRACT, recommended(**below, **other))

    def test_nested_else_chains_count_as_deep_nesting(self):
        self.assertIn(EXTRACT, recommended(nested_if_chains_with_else=2, branch_count=8))

    def test_direct_patterns_take_priority_over_extract(self):
        both_patterns = dict(nested_if_chains=1, map_candidate_loops=1)
        extract = dict(branch_count=8, max_if_nesting=3)
        self.assertEqual(recommended(**both_patterns, **extract),
                         {"refactor_collapse_ifs_with_and", "refactor_lambda_map"})
        self.assertEqual(recommended(nested_if_chains=1, **extract),
                         {"refactor_collapse_ifs_with_and", EXTRACT})

    def test_ties_go_to_the_stronger_activation_metric(self):
        self.assertEqual(recommended(nested_if_chains=1, map_candidate_loops=2,
                                     filter_map_candidate_loops=3),
                         {"refactor_lambda_filter_map", "refactor_lambda_map"})


class InvariantTests(unittest.TestCase):
    """Propiedades que deben cumplirse para cualquier método, comprobadas sobre una muestra
    pseudoaleatoria (semilla fija) de métricas plausibles."""

    @classmethod
    def setUpClass(cls):
        rng = random.Random(2026)
        cls.rows = [metrics(loc=rng.randint(1, 250), statement_count=rng.randint(1, 120),
                            branch_count=rng.randint(0, 20), max_if_nesting=rng.randint(0, 5),
                            nested_if_chains_with_else=rng.randint(0, 3),
                            foreach_count=rng.randint(0, 4),
                            **{m: rng.choice([0, 0, 0, 1, 2]) for m in PATTERN_RULES.values()})
                    for _ in range(400)]
        cls.labels = [mc.classify_from_metrics(row) for row in cls.rows]

    def test_output_is_one_binary_flag_per_technique(self):
        for labels in self.labels:
            self.assertEqual(set(labels), set(TARGETS))
            self.assertTrue(set(labels.values()) <= {0, 1})

    def test_never_more_than_two_techniques(self):
        self.assertLessEqual(max(sum(labels.values()) for labels in self.labels), 2)

    def test_a_technique_is_only_recommended_when_its_rule_holds(self):
        for row, labels in zip(self.rows, self.labels):
            for technique, metric in PATTERN_RULES.items():
                if labels[technique]:
                    self.assertGreater(row[metric], 0)
            if labels[EXTRACT]:
                self.assertGreaterEqual(extract_conditions_met(row), 2)

    def test_slots_are_never_left_empty_when_a_rule_holds(self):
        for row, labels in zip(self.rows, self.labels):
            applicable = sum(row[m] > 0 for m in PATTERN_RULES.values()) \
                + (extract_conditions_met(row) >= 2)
            self.assertEqual(sum(labels.values()), min(2, applicable))

    def test_is_deterministic(self):
        self.assertEqual([mc.classify_from_metrics(row) for row in self.rows], self.labels)


class ClassifierScriptTests(TempDirTestCase):
    """metrics_classifier.py como script: lee el agregado y escribe el dataset clasificado."""

    def run_script(self, frame):
        data, out = self.tmp / "data", self.tmp / "out"
        data.mkdir()
        frame.to_csv(data / "aggregated_method_data.csv", index=False)
        env = {"DATA_DIR": str(data), "CLASSIFIED_DATASET": str(out / "classified.csv")}
        with mock.patch.dict("os.environ", env), captured_output() as self.output:
            mc.main()
        return pd.read_csv(out / "classified.csv")

    def test_adds_the_recommendations_and_keeps_every_method(self):
        frame = pd.DataFrame([dict(metrics(map_candidate_loops=1), project="p", file="A.java"),
                              dict(metrics(), project="p", file="B.java")])
        result = self.run_script(frame)
        self.assertEqual(list(result["file"]), ["A.java", "B.java"])
        self.assertTrue(set(frame.columns) <= set(result.columns))
        self.assertEqual(result.loc[0, "refactor_lambda_map"], 1)
        self.assertEqual(int(result.loc[1, TARGETS].sum()), 0)

    def test_existing_labels_are_replaced_by_the_recommendations(self):
        frame = pd.DataFrame([dict(metrics(), project="p", file="A.java",
                                   **{t: 1 for t in TARGETS})])
        result = self.run_script(frame)
        self.assertEqual(int(result.loc[0, TARGETS].sum()), 0)
        # y se compara con ellas: cinco etiquetas de referencia y ninguna recomendada
        self.assertRegex(self.output.getvalue(), r"micro +5 +0 +0\.0% +0\.0% +0\.0%")


if __name__ == "__main__":
    unittest.main()
