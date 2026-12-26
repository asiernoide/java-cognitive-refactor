"""lib/lambda_rescoring.py: la regla de selección del bucle aplicada de nuevo, con otros λ,
a los candidatos de un log, y las métricas sobre bases fijas del dataset clasificado."""

import json
import unittest

import pandas as pd

from lib import lambda_rescoring as rescoring
from tests.support import TempDirTestCase, captured_output

EM, COLLAPSE, MAP = "refactor_extract_method", "refactor_collapse_ifs_with_and", "refactor_lambda_map"
TECHNIQUES = [EM, COLLAPSE, MAP, "refactor_lambda_filter_map", "refactor_lambda_reduce"]


def row(line, cc, cyclo, techniques):
    return {"project": "p", "file": "A.java", "method_start_line": line,
            "cognitive_complexity": cc, "cyclomatic_complexity": cyclo,
            **{t: int(t in techniques) for t in TECHNIQUES}}


def candidate(line, technique, base, cc, cyclo, ts="2026-09-10T10:00:00"):
    return {"event": "candidate", "schema_version": 2, "project": "p", "file": "A.java",
            "start_line": line, "technique": technique, "base_cc": base[0], "base_cyclo": base[1],
            "candidate_cc": cc, "candidate_cyclo": cyclo, "valid": True, "timestamp": ts}


# Línea 10: Extract baja más la CC pero sube la ciclomática (S = 20 − 4λ) y Collapse no
#           la sube (S = 12): con λ < 2 gana Extract; con λ = 2 empatan y gana Collapse
#           por menor ciclomática; con λ > 2 gana Collapse.
# Línea 20: único candidato con S = 2 − 4λ: solo se acepta con λ = 0.
# Línea 30: elegible, pero sin ningún candidato válido.
# Línea 40: sin técnica recomendada.
# Línea 50: dos técnicas exactamente empatadas.
DATASET = [row(10, 30, 10, [EM, COLLAPSE]), row(20, 20, 5, [EM]), row(30, 40, 12, [EM]),
           row(40, 25, 9, []), row(50, 20, 5, [EM, MAP])]
LOG = [
    candidate(10, EM, (30, 10), 10, 14), candidate(10, COLLAPSE, (30, 10), 18, 8),
    candidate(20, EM, (20, 5), 18, 9),
    {"event": "candidate", "schema_version": 2, "project": "p", "file": "A.java",
     "start_line": 30, "technique": EM, "valid": False, "reason": "la firma cambió"},
    candidate(50, EM, (20, 5), 10, 5), candidate(50, MAP, (20, 5), 10, 5),
    {"event": "decision", "schema_version": 2, "project": "p", "file": "A.java",
     "start_line": 10, "status": "kept", "technique": EM, "base_cc": 30, "chosen_cc": 10},
]


def dataset_frame():
    df = pd.DataFrame(DATASET)
    df["key"] = list(zip(df["project"], df["file"], df["method_start_line"]))
    df["eligible"] = df[TECHNIQUES].sum(axis=1) > 0
    return df


def by_line(decisions):
    return {key[2]: technique for key, technique in decisions.items()}


class DecisionTests(unittest.TestCase):
    def test_lambda_changes_which_technique_wins(self):
        self.assertEqual(by_line(rescoring.decisions_for(LOG, 0))[10], EM)
        self.assertEqual(by_line(rescoring.decisions_for(LOG, 1))[10], EM)
        self.assertEqual(by_line(rescoring.decisions_for(LOG, 3))[10], COLLAPSE)

    def test_equal_scores_prefer_the_lower_cyclomatic_complexity(self):
        # con λ = 2 los dos tienen S = 12; Collapse deja la ciclomática en 8 y Extract en 14
        self.assertEqual(by_line(rescoring.decisions_for(LOG, 2))[10], COLLAPSE)

    def test_a_candidate_is_accepted_only_with_a_positive_score(self):
        self.assertIn(20, by_line(rescoring.decisions_for(LOG, 0)))
        self.assertNotIn(20, by_line(rescoring.decisions_for(LOG, 0.5)))  # S = 0

    def test_only_valid_candidates_take_part(self):
        self.assertNotIn(30, by_line(rescoring.decisions_for(LOG, 0)))

    def test_ties_are_broken_reproducibly(self):
        runs = {by_line(rescoring.decisions_for(LOG, 1, seed=7))[50] for _ in range(3)}
        self.assertEqual(len(runs), 1)
        self.assertTrue(runs <= {EM, MAP})

    def test_a_repeated_pair_uses_its_last_candidate(self):
        log = LOG + [candidate(20, EM, (20, 5), 4, 5, ts="2026-09-10T11:00:00")]
        self.assertIn(20, by_line(rescoring.decisions_for(log, 1)))

    def test_only_the_first_step_takes_part(self):
        later = {**candidate(20, EM, (9, 5), 1, 1, ts="2026-09-10T11:00:00"), "step": 2}
        self.assertEqual(rescoring.method_candidates(LOG + [later]), rescoring.method_candidates(LOG))


class FixedBaseTests(unittest.TestCase):
    def setUp(self):
        self.results = {r["lambda"]: r for r in
                        rescoring.evaluate(LOG, dataset_frame(), [0, 1, 3], cc_threshold=15)}

    def test_bases_do_not_change_with_lambda(self):
        for r in self.results.values():
            self.assertEqual((r["methods_all"], r["methods_eligible"]), (5, 4))
            self.assertEqual(r["valid_candidates"], 5)
            self.assertEqual(r["cc_all_before"], 30 + 20 + 40 + 25 + 20)

    def test_resolved_methods_are_counted_on_every_base(self):
        r = self.results[0]  # aceptados: 10 (CC 10), 20 (CC 18) y 50 (CC 10)
        self.assertEqual(r["accepted"], 3)
        self.assertEqual((r["resolved_accepted"], r["resolved_eligible"], r["resolved_all"]),
                         (2, 2, 2))
        self.assertAlmostEqual(r["resolved_accepted_pct"], 200 / 3)
        self.assertEqual((r["resolved_eligible_pct"], r["resolved_all_pct"]), (50.0, 40.0))

    def test_methods_not_accepted_keep_their_complexity(self):
        r = self.results[1]  # aceptados: 10 (30 -> 10) y 50 (20 -> 10)
        self.assertEqual(r["cc_all_after"], r["cc_all_before"] - 20 - 10)
        self.assertEqual(r["accepted_sum_delta_cc"], 30)
        self.assertEqual(r["accepted_cyclo_up"], 1)

    def test_accepted_by_technique_and_ties(self):
        r = self.results[3]
        self.assertEqual(r[f"accepted_{COLLAPSE}"], 1)
        self.assertEqual(r["accepted_ties"], 1)


class ObservedRunTests(unittest.TestCase):
    def test_a_tied_technique_counts_as_the_same_decision(self):
        observed = [
            {"event": "decision", "project": "p", "file": "A.java", "start_line": 10,
             "status": "kept", "technique": EM},
            {"event": "decision", "project": "p", "file": "A.java", "start_line": 20,
             "status": "keep_original"},
            {"event": "decision", "project": "p", "file": "A.java", "start_line": 30,
             "status": "no_valid_candidate"},
            {"event": "decision", "project": "p", "file": "A.java", "start_line": 50,
             "status": "kept", "technique": MAP},
        ]
        for seed in range(5):
            with self.subTest(seed=seed):
                [r] = rescoring.evaluate(LOG, dataset_frame(), [1], seed=seed,
                                         observed={1: observed})
                self.assertEqual((r["observed_accepted"], r["observed_same_outcome"],
                                  r["observed_same_decision"]), (2, 4, 4))


class CliTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "log.jsonl"
        self.log.write_text("".join(json.dumps(e) + "\n" for e in LOG), encoding="utf-8")
        self.dataset = self.tmp / "classified.csv"
        pd.DataFrame(DATASET).to_csv(self.dataset, index=False)

    def run_cli(self, *args):
        out = self.tmp / "out.csv"
        rescoring.main(["--log", str(self.log), "--dataset", str(self.dataset),
                        "--format", "csv", "--out", str(out), *args])
        return {r.split(",")[0]: r.split(",")[1:] for r in
                out.read_text(encoding="utf-8").splitlines()}

    def test_one_column_per_lambda(self):
        rows = self.run_cli("--lambdas", "0,1,3", "--observed", f"1={self.log}")
        self.assertEqual(rows["métrica"], ["λ=0", "λ=1", "λ=3"])
        self.assertEqual(rows["Aceptados"], ["3", "2", "2"])
        self.assertEqual(rows["Aceptados en la ejecución observada"], ["—", "1", "—"])

    def test_observed_runs_need_their_lambda(self):
        with captured_output(), self.assertRaises(SystemExit):
            self.run_cli("--lambdas", "0", "--observed", f"1={self.log}")

    def test_the_dataset_must_be_the_classified_one(self):
        pd.DataFrame([{"project": "p", "file": "A.java", "method_start_line": 1}]).to_csv(
            self.dataset, index=False)
        with self.assertRaises(ValueError):
            self.run_cli()


if __name__ == "__main__":
    unittest.main()
