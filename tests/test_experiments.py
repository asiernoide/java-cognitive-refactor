"""Muestra fija de métodos y variabilidad entre ejecuciones."""

import random
import unittest
from unittest import mock

import pandas as pd

import sample_methods
from lib import dataset, run_variability, strategy_comparison
from lib.techniques import TARGETS
from tests.support import TempDirTestCase, captured_output, requires_git, requires_java
from tests.test_refactor_loop import MAP, REL_FILE, PROJECT, HarnessMixin, stream_version

EXTRACT, COLLAPSE = TARGETS[0], TARGETS[1]


def classified(size=400, seed=3):
    """Dataset sintético: un proyecto grande, dos pequeños y técnicas repartidas."""
    rng = random.Random(seed)
    rows = []
    for i in range(size):
        chosen = rng.choice([[], [EXTRACT], [EXTRACT], [COLLAPSE], [EXTRACT, MAP]])
        rows.append({"project": rng.choice(["grande"] * 6 + ["medio"] * 3 + ["mini"]), "file": f"F{i}.java",
                     "method_start_line": i, **{t: int(t in chosen) for t in TARGETS}})
    return pd.DataFrame(rows)


class SampleTests(TempDirTestCase):
    def test_every_stratum_is_represented_in_proportion(self):
        data = classified()
        chosen = sample_methods.sample(data, 100, seed=42)
        methods = data[dataset.labelled(data)]
        self.assertEqual(len(chosen), 100)
        self.assertTrue(dataset.labelled(chosen).all())
        strata = lambda df: df.groupby(["project", *TARGETS]).size()
        expected = strata(methods) * 100 / len(methods)
        difference = strata(chosen).reindex(expected.index, fill_value=0) - expected
        self.assertLess(difference.abs().max(), 1)

    def test_depends_only_on_the_seed_and_the_methods(self):
        data = classified()
        first = sample_methods.sample(data, 50, seed=1)[dataset.KEY]
        shuffled = data.sample(frac=1, random_state=9)
        again = sample_methods.sample(shuffled, 50, seed=1)[dataset.KEY]
        self.assertEqual(set(first.itertuples(index=False)), set(again.itertuples(index=False)))
        other = sample_methods.sample(data, 50, seed=2)[dataset.KEY]
        self.assertNotEqual(set(first.itertuples(index=False)), set(other.itertuples(index=False)))

    def test_the_file_selects_those_methods_of_the_dataset(self):
        path, out = self.tmp / "classified.csv", self.tmp / "sample.csv"
        data = classified()
        data.to_csv(path, index=False)
        with mock.patch.dict("os.environ", {"CLASSIFIED_DATASET": str(path)}), captured_output():
            sample_methods.main(["--size", "30", "--project", "grande,mini", "--out", str(out)])
        chosen = dataset.load_classified(path, methods_file=out)
        self.assertEqual(len(chosen), 30)
        self.assertLessEqual(set(chosen["project"]), {"grande", "mini"})
        self.assertEqual(set(dataset.load_classified(path, {"mini"}, out)["project"]), {"mini"})

        data.drop(index=chosen.index[0]).to_csv(path, index=False)   # se regeneró el dataset
        with self.assertRaisesRegex(dataset.DatasetError, "1 métodos .* no están en el dataset"):
            dataset.load_classified(path, methods_file=out)
        out.write_text("project,file\na,b\n", encoding="utf-8")
        with self.assertRaisesRegex(dataset.DatasetError, "method_start_line"):
            dataset.load_classified(path, methods_file=out)


@requires_java
@requires_git
class RepeatedRunsTests(HarnessMixin, TempDirTestCase):
    def test_two_runs_over_the_same_sample_do_not_interfere(self):
        run = self.harness(lambda call: stream_version(call.method, "trim"),
                           {"trimAll": [MAP], "upperAll": [MAP], "lowerAll": [MAP]})
        sample = self.tmp / "sample.csv"
        pd.DataFrame([{"project": PROJECT, "file": REL_FILE, "method_start_line": line}
                      for line, name in run.lines.items() if name != "lowerAll"]).to_csv(sample, index=False)
        logs = []
        for run_id in ("r1", "r2"):
            run.run("--run-id", run_id, "--methods-file", str(sample))
            self.assertEqual(run.llm.methods_requested(), {"trimAll", "upperAll"})
            logs.append(run.root / f"refactor_log_{run_id}.jsonl")
        out = self.tmp / "out.csv"
        run_variability.main([*map(str, logs), "--format", "csv", "--out", str(out)])
        text = out.read_text(encoding="utf-8")
        self.assertIn("métrica,r1,r2,Media,Desv. típica", text)
        self.assertIn("Aceptados,2,2,2.0,0.0", text)
        self.assertIn("Configuración,misma", text)
        self.assertIn("Mismo ΔCC (%),100.0", text)


def log_of(model, decisions):
    """Log con {línea: (técnica aplicada o None, ΔCC, técnicas válidas, técnicas no válidas)}."""
    entries = [{"event": "run_config", "model": model}]
    for line, (technique, delta, valid, invalid) in decisions.items():
        where = {"project": "p", "file": "A.java", "start_line": line}
        entries += [{"event": "candidate", **where, "technique": t, "valid": t in valid}
                    for t in [*valid, *invalid]]
        entries.append({"event": "decision", **where, "base_cc": 20,
                        **({"status": "kept", "technique": technique, "chosen_cc": 20 - delta} if technique
                           else {"status": "keep_original"})})
    entries.append({"event": "decision", "project": "p", "file": "A.java", "start_line": 99,
                    "status": "no_technique"})
    return entries


class VariabilityTests(unittest.TestCase):
    A = log_of("m1", {1: ("x", 10, ["x"], []), 2: ("x", 5, ["x"], ["y"]), 3: (None, 0, [], ["x"])})
    B = log_of("m1", {1: ("x", 10, ["x"], []), 2: ("y", 7, ["x", "y"], []), 3: ("x", 1, ["x"], [])})
    C = log_of("m2", {1: (None, 0, ["x"], []), 2: ("x", 5, ["x"], ["y"])})

    def test_comparison_of_two_runs(self):
        result = run_variability.compare(run_variability.outcomes(self.A), run_variability.outcomes(self.B))
        self.assertEqual(result["methods"], 3)                              # sin contar no_technique
        self.assertAlmostEqual(result["same_decision"], 200 / 3)            # difieren en el 3
        self.assertAlmostEqual(result["same_technique"], 50)                # 1 sí, 2 no
        self.assertAlmostEqual(result["same_validity"], 50)                 # 1x, 2x sí; 2y, 3x no
        self.assertAlmostEqual(result["same_delta"], 100 / 3)
        self.assertAlmostEqual(result["delta_difference"], (0 + 2 + 1) / 3)

    def test_pairs_are_grouped_by_configuration(self):
        columns, rows = run_variability.comparison_table(["a", "b", "c"], [self.A, self.B, self.C])
        self.assertEqual(columns, ["a / b", "a / c", "b / c", "Media, otra configuración"])
        self.assertEqual(rows[0][1:], ["misma", "otra", "otra", None])
        self.assertEqual(rows[1][1:], [3, 2, 2, 2.0])

    def test_totals_use_the_methods_of_every_run(self):
        columns, rows = run_variability.runs_table(["a", "b", "c"], [self.A, self.B, self.C], 15)
        self.assertEqual(columns, ["a", "b", "c", "Media", "Desv. típica"])
        self.assertEqual([row[:4] for row in rows], [
            ["Métodos en todas", 2, 2, 2], ["Aceptados", 2, 2, 1], ["Σ ΔCC", 15, 17, 5],
            ["Con CC ≤ 15 al final", 2, 2, 1]])


class StrategyComparisonTests(unittest.TestCase):
    @staticmethod
    def log(strategy, *methods):
        entries = [{"event": "run_config", "strategy": strategy}]
        for line, (technique, final_cc, extra) in enumerate(methods):
            where = {"project": "p", "file": "A.java", "start_line": line, "technique": technique}
            entries += [{"event": "llm_call", "ok": True, "prompt_tokens": 60, "completion_tokens": 40,
                         "tokens": 100},
                        {"event": "candidate", **where, "valid": True},
                        {"event": "decision", **where, "base_cc": 20, "base_cyclo": 10, **extra,
                         **({"status": "keep_original"} if final_cc is None else
                            {"status": "kept", "chosen_cc": final_cc, "chosen_cyclo": 12})}]
        return entries

    def test_both_strategies_on_the_same_methods(self):
        reference = self.log("recommended", (EXTRACT, 10, {}), (MAP, 18, {}), (EXTRACT, None, {}))
        baseline = self.log("baseline",
                            ("alternative_1", 15, {"declared_technique": "Extract Method, guard clauses",
                                                   "recommended": [EXTRACT]}),
                            ("alternative_1", None, {"recommended": [MAP]}),
                            ("alternative_1", 16, {"declared_technique": "Replace switch with map lookup",
                                                   "recommended": [EXTRACT]}))
        columns, rows = strategy_comparison.comparison_table(["rec", "libre"], [reference, baseline])
        table = {row[0]: row[1:] for row in rows}
        self.assertEqual(columns, ["rec", "libre"])
        self.assertEqual(table["Estrategia"], ["recommended", "baseline"])
        self.assertEqual(table["Aceptados"], [2, 2])
        self.assertEqual(table["Σ ΔCC"], [12, 9])
        self.assertEqual(table["CC media final"], [16.0, 17.0])
        self.assertEqual(table["Ciclomática media final"], [34 / 3, 34 / 3])
        self.assertEqual(table["Con CC ≤ 15 al final"], [1, 1])
        self.assertEqual(table["Métodos con más ΔCC que rec"], [0, 1])
        self.assertEqual(table["Métodos con menos ΔCC que rec"], [0, 2])
        self.assertEqual(table["Tokens totales (log entero)"], [300, 300])
        self.assertEqual(table["Tokens por punto de CC reducido"], [25.0, 300 / 9])
        self.assertEqual(table["Usan Extract Method"], [1, 1])
        self.assertEqual(table["Usan Guard clauses"], [0, 1])
        self.assertEqual(table["Usan Otra"], [0, 1])
        self.assertEqual(table["Usan alguna técnica recomendada (% de aceptados)"], [100.0, 50.0])

    def test_steps(self):
        single = self.log("recommended", (EXTRACT, 18, {"chosen_max_cc": 16}))
        steps = self.log("recommended", (EXTRACT, 17, {"chosen_max_cc": 9, "steps": 2,
                                                       "techniques": [EXTRACT, COLLAPSE]}))
        steps[0]["max_steps"] = 3
        table = {row[0]: row[1:] for row in strategy_comparison.comparison_table(["1", "3"], [single, steps])[1]}
        self.assertEqual(table["Refactors por método, como máximo"], [1, 3])
        self.assertEqual(table["Pasos aplicados por método aceptado"], [1.0, 2.0])
        self.assertEqual(table["Con CC ≤ 15 al final"], [0, 0])
        self.assertEqual(table["Sin ningún método con CC > 15 al final (%)"], [0.0, 100.0])
        self.assertEqual(table["Usan Colapsar if con &&"], [0, 1])

    def test_declared_techniques(self):
        collapse, filter_map, reduce = TARGETS[1], TARGETS[3], TARGETS[4]
        for text, expected in {
            "Extract Method": {EXTRACT}, "extracted private helper methods": {EXTRACT},
            "Collapse nested ifs": {collapse}, "merge conditionals with &&": {collapse},
            "Combine nested if conditions, Extract Method": {collapse, EXTRACT},
            "Stream filter/map": {filter_map}, "stream().filter().map()": {filter_map},
            "Replace loop with stream map": {MAP}, "Stream reduction": {reduce},
            "Replace loop with streams": {"Streams"}, "Guard Clauses to reduce nesting": {"Guard clauses"},
            "refactor_extract_method, refactor_lambda_reduce": {EXTRACT, reduce},
            "Early return": {"Guard clauses"}, "Replace switch with map lookup": {"Otra"}, "Switch expression": {"Otra"}, "": {"Otra"},
        }.items():
            with self.subTest(text=text):
                self.assertEqual(strategy_comparison.declared_techniques(text), expected)


if __name__ == "__main__":
    unittest.main()
