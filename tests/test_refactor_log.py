"""lib/refactor_log.py: lectura de logs v1 (sin `event`) y v2, y su resumen por línea de
comandos. Los logs v1 reproducen el formato de los ficheros ya generados por el bucle."""

import json
import unittest

from lib import refactor_log
from tests.support import TempDirTestCase, captured_output

EM, MAP = "refactor_extract_method", "refactor_lambda_map"


def method(start_line, project="p", file="A.java"):
    return {"project": project, "file": file, "start_line": start_line}


def v1_candidate(start_line, technique, cc, kept=False, ts="2026-09-10T10:00:00", **extra):
    return {**method(start_line), "technique": technique, "base_cc": 30, "base_cyclo": 10,
            "candidate_cc": cc, "candidate_cyclo": 9, "candidate_loc": 40, "score": 30 - cc,
            "valid": True, "kept": kept, "timestamp": ts, **extra}


def v1_kept(start_line, technique, cc):
    """En v1 la decisión `kept` repetía los campos del candidato elegido."""
    return {**method(start_line), "status": "kept", "decision": "kept+commit",
            "technique": technique, "base_cc": 30, "base_cyclo": 10, "candidate_cc": cc,
            "candidate_cyclo": 9, "candidate_loc": 40, "score": 30 - cc}


# Log v1 pequeño con todo lo que aparece en los logs reales:
#  - línea 10: dos candidatos válidos, se acepta uno (CC 30 -> 12)
#  - línea 20: un candidato válido que no mejora lo bastante -> keep_original
#  - línea 30: el candidato no parsea (fila no válida) y la ejecución se repite: la
#    segunda vez da un candidato válido que se acepta (CC 30 -> 20), y una fila
#    del candidato está duplicada
#  - línea 40: sin técnica; además una llamada de lote, un error de lote y un aviso
#    del límite de ciclomática
LEGACY = [
    {"event": "llm_batch", "project": "p", "methods": 3, "tokens": 1000},
    {"event": "batch", "project": "p", "methods": 3, "reason": "LLM error: timeout"},
    v1_candidate(10, EM, 12, kept=True), v1_candidate(10, MAP, 25), v1_kept(10, EM, 12),
    v1_candidate(20, EM, 29, kept=True),
    {**method(20), "status": "keep_original", "decision": "keep_original", "base_cc": 30},
    {"project": "p", "file": "A.java", "signature": "c()", "technique": EM,
     "reason": "no parsea o no se encuentra el método", "valid": False},
    {**method(30), "status": "no_valid_candidate", "base_cc": 30},
    v1_candidate(30, EM, 20, kept=True, ts="2026-09-10T11:00:00"),
    v1_candidate(30, EM, 20, kept=True, ts="2026-09-10T11:00:00"),
    v1_kept(30, EM, 20),
    {**method(30), "base_cc": 30, "base_cyclo": 10, "reason": "descartados candidatos"},
    {**method(40), "status": "no_technique"},
]


class RunFilesTests(TempDirTestCase):
    """Nombres de los logs de cada ejecución y borrado parcial."""

    def test_run_ids_are_safe_file_names(self):
        for good in ("lambda_0", "lambda_0.5", "2026-09-10", "v4.1-flash"):
            self.assertEqual(refactor_log.check_run_id(good), good)
        for bad in ("", "../x", "a/b", "a b", ".oculto", "w0", "lambda_w3"):
            with self.subTest(run_id=bad), self.assertRaises(ValueError):
                refactor_log.check_run_id(bad)

    def test_worker_logs_belong_to_their_run(self):
        default, named = refactor_log.log_path(self.tmp), refactor_log.log_path(self.tmp, "x")
        for path in (refactor_log.worker_log_path(default, 0), refactor_log.worker_log_path(named, 0),
                     refactor_log.worker_log_path(named, 12), named):
            path.write_text("", encoding="utf-8")
        self.assertEqual([p.name for p in refactor_log.worker_logs(default)], ["refactor_log_w0.jsonl"])
        self.assertEqual([p.name for p in refactor_log.worker_logs(named)],
                         ["refactor_log_x_w0.jsonl", "refactor_log_x_w12.jsonl"])

    def test_forget_removes_everything_about_a_project(self):
        log = self.tmp / "log.jsonl"
        entries = [{"event": "run_config"}, {"event": "llm_call", "project": "p"},
                   {**method(1), "status": "kept"}, {**method(1, project="q"), "status": "kept"}]
        log.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        refactor_log.forget(log, {"p"})
        self.assertEqual(refactor_log.read_log(log), [entries[0], entries[3]])
        refactor_log.forget(log)
        self.assertFalse(log.exists())
        refactor_log.forget(log)   # no falla si no existe


class DryRunTests(unittest.TestCase):
    REAL = [{"event": "run_config", "dry_run": False, "cyclo_penalty": 1.0},
            {"event": "decision", **method(1), "status": "kept"}]
    DRY = [{"event": "run_config", "dry_run": True, "cyclo_penalty": 9.0},
           {"event": "decision", **method(1), "status": "keep_original", "dry_run": True},
           {"event": "decision", **method(2), "status": "kept_dry_run", "dry_run": True}]

    def test_a_dry_run_does_not_change_the_results_of_a_log(self):
        summary = refactor_log.summarize(self.REAL + self.DRY)
        self.assertEqual((summary["methods"], summary["status_kept"], summary["status_kept_dry_run"]),
                         (1, 1, 0))
        self.assertEqual(refactor_log.last_run_config(self.REAL + self.DRY)["cyclo_penalty"], 1.0)

    def test_a_log_with_only_dry_runs_can_be_inspected(self):
        summary = refactor_log.summarize(self.DRY)
        self.assertEqual((summary["methods"], summary["status_kept_dry_run"]), (2, 1))


class LegacyLogTests(unittest.TestCase):
    def setUp(self):
        self.summary = refactor_log.summarize(LEGACY, cc_threshold=15)

    def test_entries_are_classified_by_their_fields(self):
        events = [refactor_log.event_of(e) for e in LEGACY]
        self.assertEqual(events.count(refactor_log.LLM_CALL), 2)
        self.assertEqual(events.count(refactor_log.CANDIDATE), 6)
        self.assertEqual(events.count(refactor_log.DECISION), 5)
        self.assertEqual(events.count(refactor_log.FILTER), 1)

    def test_the_old_figure_adds_the_accepted_decisions_to_the_candidates(self):
        self.assertEqual(self.summary["rows_with_candidate_cc"], 7)
        self.assertEqual(self.summary["valid_candidate_rows"], 5)
        self.assertEqual(self.summary["valid_candidate_pairs"], 4)
        self.assertEqual(self.summary["repeated_candidate_rows"], 1)
        self.assertEqual(self.summary["invalid_candidate_rows"], 1)

    def test_each_method_counts_once_with_its_last_decision(self):
        s = self.summary
        self.assertEqual((s["methods"], s["decision_rows"]), (4, 5))
        self.assertEqual((s["status_kept"], s["status_keep_original"], s["status_no_technique"],
                          s["status_no_valid_candidate"]), (2, 1, 1, 0))

    def test_accepted_metrics_use_the_applied_candidate(self):
        s = self.summary
        self.assertEqual(s["accepted_cc_le_threshold"], 1)
        self.assertEqual(s["accepted_cc_le_threshold_pct"], 50.0)
        self.assertEqual(s["accepted_delta_cc"], (30 - 12) + (30 - 20))
        self.assertEqual(s["accepted_delta_cyclo"], -2)

    def test_llm_calls_and_their_failures(self):
        s = self.summary
        self.assertEqual((s["llm_calls"], s["llm_calls_failed"], s["llm_tokens"]), (2, 1, 1000))
        self.assertEqual(s["schema_versions"], "v1")


class SharedCandidatesTests(unittest.TestCase):
    def test_a_log_derived_from_another_shares_its_candidates(self):
        derived = [e for e in LEGACY if e.get("start_line") != 10] + [
            v1_candidate(10, EM, 14, kept=True, ts="2026-09-10T12:00:00"), v1_kept(10, EM, 14)]
        summary = refactor_log.summarize(derived, reference=LEGACY)
        # comparte los de las líneas 20 y 30 (con la fila repetida); el de la 10 es nuevo
        self.assertEqual(summary["valid_candidates_shared_with_reference"], 3)
        self.assertEqual(summary["valid_candidate_rows"], 4)


class SummaryCliTests(TempDirTestCase):
    def write(self, name, entries):
        path = self.tmp / name
        path.write_text("".join(json.dumps(e) + "\n" for e in entries) + "\nno es json\n",
                        encoding="utf-8")
        return path

    def test_csv_has_one_column_per_log(self):
        a = self.write("a.jsonl", LEGACY)
        b = self.write("b.jsonl", [{"event": "run_config", "schema_version": 2,
                                    "cyclo_penalty": 0.5}, *LEGACY])
        out = self.tmp / "summary.csv"
        refactor_log.main([str(a), str(b), "--labels", "A", "B", "--format", "csv",
                           "--out", str(out)])
        rows = {r.split(",")[0]: r.split(",")[1:] for r in
                out.read_text(encoding="utf-8").splitlines()}
        self.assertEqual(rows["métrica"], ["A", "B"])
        self.assertEqual(rows["Candidatos válidos (filas)"], ["5", "5"])
        self.assertEqual(rows["Candidatos válidos idénticos a los del primer log"], ["5", "5"])
        self.assertEqual(rows["λ de las ejecuciones (run_config)"], ["—", "0.5"])
        self.assertEqual(rows["Versión del esquema"], ["v1", "v1+v2"])

    def test_latex_uses_booktabs_and_decimal_commas(self):
        log = self.write("lambda_0.jsonl", LEGACY)
        with captured_output() as output:
            refactor_log.main([str(log), "--format", "latex"])
        text = output.getvalue()
        self.assertIn(r"\toprule", text)
        self.assertIn("50{,}0", text)
        self.assertIn("lambda\\_0", text)

    def test_labels_must_match_the_logs(self):
        log = self.write("a.jsonl", LEGACY)
        with captured_output(), self.assertRaises(SystemExit):
            refactor_log.main([str(log), "--labels", "A", "B"])


if __name__ == "__main__":
    unittest.main()
