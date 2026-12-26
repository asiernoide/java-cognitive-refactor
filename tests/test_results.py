"""Análisis de resultados: por qué no mejora un método y ejemplos antes/después."""

import csv
import json
import sys
import unittest
from unittest import mock

import pandas as pd

import export_examples
from lib import failure_analysis as failures
from tests.support import TempDirTestCase, captured_output, git, requires_git, requires_java
from tests.test_classifier import metrics
from tests.test_refactor_log import LEGACY
from tests.test_refactor_loop import (EXTRACT, FAKE_EXTRACT, MAP, PROJECT, REAL_EXTRACT,
                                      TRIM_WITH_STREAMS, HarnessMixin)


def decision(line, status, **fields):
    return {"event": "decision", "project": "p", "file": "A.java", "start_line": line,
            "signature": f"m{line}()", "status": status, **fields}


def candidate(line, technique, **fields):
    return {"event": "candidate", "project": "p", "file": "A.java", "start_line": line,
            "signature": f"m{line}()", "technique": technique, **fields}


def valid(line, technique, base_cc, cc):
    return candidate(line, technique, valid=True, base_cc=base_cc, candidate_cc=cc)


ENTRIES = [
    decision(1, "kept"),
    decision(2, "no_technique"), decision(3, "no_technique"),
    valid(4, EXTRACT, 20, 20), decision(4, "keep_original"),
    valid(5, EXTRACT, 20, 12), valid(5, MAP, 20, 21), decision(5, "keep_original"),
    decision(6, "keep_original", reason="todos los candidatos superan el límite de ciclomática (safety)"),
    candidate(7, MAP, valid=False, reason="no parsea: (line 3,col 1) Parse error. Found \"}\""),
    candidate(7, MAP, valid=False, reason="no parsea: (line 9,col 1) Parse error. Found \"else\""),
    candidate(7, EXTRACT, valid=False, reason="no se encuentra el método A.m7(): cambió la firma"),
    decision(7, "no_valid_candidate"),
    decision(8, "llm_error", reason="falló tras reintentos: LLM error: HTTP 503: overloaded (batch+stream)"),
    decision(9, "not_found", reason="método no localizado en el proyecto original"),
    decision(9, "kept_dry_run", dry_run=True),
]
DATASET = pd.DataFrame([
    dict(metrics(branch_count=9 if line == 2 else 0), project="p", file="A.java",
         method_start_line=line, method_name=f"m{line}", cognitive_complexity=15 + line)
    for line in range(1, 10)])


class FailureAnalysisTests(TempDirTestCase):
    def test_every_method_without_refactor_has_a_cause(self):
        causes = {key[2]: cause for key, cause in failures.explain(ENTRIES, DATASET).items()}
        self.assertEqual(causes, {
            1: failures.REFACTORED,
            2: "sin recomendación: a un criterio de Extract Method (cumple «muchas ramas»)",
            3: "sin recomendación: ningún criterio",
            4: "se mantiene el original: ningún candidato reduce la CC",
            5: "se mantiene el original: baja la CC a costa de la ciclomática",
            6: "se mantiene el original: todos superan el límite de ciclomática",
            7: "sin candidato válido: no parsea",
            8: "sin candidato válido: error de la API",
            9: "otros: not_found"})

    def test_reasons_of_the_log_have_a_cause(self):
        for reason, cause in {
            "LLM error: respuesta truncada por el límite de tokens (finish_reason=length)":
                "respuesta truncada",
            "no parsea: (line 2) Use of patterns with instanceof is not supported.":
                "sintaxis que el analizador no admite",
            "el candidato añade métodos que ya existen en la clase: A.x()": "altera otros métodos del fichero",
            "el LLM no devolvió ningún refactor con esta técnica": "respuesta vacía o sin la técnica pedida",
            "la firma cambió": "cambia la firma del método",                 # v1
            "algo nuevo": failures.OTHER, None: failures.OTHER,
        }.items():
            with self.subTest(reason=reason):
                self.assertEqual(failures.cause_of(reason), cause)

    def test_totals_add_up(self):
        causes = failures.explain(ENTRIES, DATASET)
        _columns, rows = failures.project_table(causes)
        self.assertEqual(rows[-1], ["Total", 8, 8])
        columns, rows = failures.technique_table(ENTRIES)
        self.assertEqual(columns, ["extract_method", "lambda_map", "Total"])
        self.assertEqual(rows[-2:], [["Total no válidos", 1, 2, 3],
                                     ["% de los generados", 100 / 3, 200 / 3, 50.0]])

    def test_reads_v1_logs(self):
        dataset = DATASET.assign(method_start_line=[10, 20, 30, 40, 50, 60, 70, 80, 90])
        causes = {key[2]: cause for key, cause in failures.explain(LEGACY, dataset).items()}
        self.assertEqual({line for line, cause in causes.items() if cause == failures.REFACTORED}, {10, 30})
        self.assertEqual(causes[20], "se mantiene el original: baja la CC a costa de la ciclomática")

    def test_report(self):
        log, dataset, out = self.tmp / "log.jsonl", self.tmp / "d.csv", self.tmp / "out.txt"
        log.write_text("\n".join(map(json.dumps, ENTRIES)), encoding="utf-8")
        DATASET.to_csv(dataset, index=False)
        for fmt, expected in (("text", "p/A.java:7  m7  CC 22"), ("latex", r"\toprule"), ("csv", "métrica,p,Total")):
            with self.subTest(format=fmt):
                failures.main([str(log), "--dataset", str(dataset), "--format", fmt, "--out", str(out)])
                self.assertIn(expected, out.read_text(encoding="utf-8"))


@requires_java
@requires_git
class ExportExamplesTests(HarnessMixin, TempDirTestCase):
    def export(self, run, *args):
        env = {"WORK_DIR": str(run.work), "DATA_DIR": str(run.root)}
        out = run.root / "ejemplos.txt"
        with mock.patch.object(sys, "argv", ["export_examples.py", "--out", str(out), *args]), \
                mock.patch.dict("os.environ", env), captured_output() as self.output:
            export_examples.main()
        return out.read_text(encoding="utf-8")

    def test_successful_and_problematic_examples(self):
        def rewrite(call):
            return {"trimAll": TRIM_WITH_STREAMS, "countNonEmpty": REAL_EXTRACT,
                    "countPositive": FAKE_EXTRACT}[call.method]
        run = self.harness(rewrite, {"trimAll": [MAP], "countNonEmpty": [EXTRACT], "countPositive": [EXTRACT]})
        run.run(cyclo_penalty=0)

        text = self.export(run)
        self.assertIn("## Exitoso: Lambda Map", text)
        self.assertIn("result.add(value.trim());", text)                     # antes
        self.assertIn(TRIM_WITH_STREAMS, text)                               # después, sin sangría
        # la extracción baja la CC (6 -> 3) pero sube la ciclomática (4 -> 5)
        self.assertIn("## Problemático: baja la CC pero sube la ciclomática", text)
        self.assertIn("private int isNonEmpty(List<Integer> row) {", text)   # con el método extraído
        self.assertIn("CC 6 → 3; ciclomática 4 → 5", text)

        # la validación funcional manda: el mismo refactor pasa a ser problemático
        commit = git(run.work_repo, "log", "--grep=lambda_map", "--format=%H").strip()
        with open(run.root / f"validation_{PROJECT}.csv", "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, ["commit", "compiles", "tests_pass", "cc_total", "detail"])
            writer.writeheader()
            writer.writerow({"commit": commit, "compiles": "no", "cc_total": 0, "detail": "falta un import"})
        text = self.export(run, "--technique", "lambda_map")
        self.assertIn("## Problemático: no compila", text)
        self.assertIn("falta un import", text)
        self.assertNotIn("Exitoso", text)

        latex = self.export(run, "--format", "latex", "--technique", "extract_method")
        self.assertEqual(latex.count(r"\begin{lstlisting}"), latex.count(r"\end{lstlisting}"))
        self.assertIn(r"List\textless{}List\textless{}Integer\textgreater{}\textgreater{}", latex)

    def test_long_methods_are_left_out_with_a_warning(self):
        run = self.harness(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]}).run()
        with self.assertRaises(SystemExit):
            self.export(run, "--max-lines", "2")
        self.assertIn("--max-lines", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
