"""Comportamiento del bucle de refactorización de principio a fin.

Cada escenario ejecuta refactor_loop.main() sobre un proyecto de ejemplo con el
analizador Java real, git real y un LLM simulado por HTTP. Solo se comprueba lo que se
observa desde fuera: el código de la copia de trabajo, sus commits, el proyecto original,
las peticiones que recibe el LLM y el log. Ningún test depende de funciones internas.
"""

import contextlib
import json
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import pandas as pd

import refactor_loop as rl
from lib import lambda_rescoring, refactor_log, scoring
from lib.techniques import TARGETS
from tests.support import (FIXTURES, JAR, FakeLLMServer, Reply, TempDirTestCase,
                           captured_output, commit_subjects, git, init_repo, is_clean, line_of,
                           requires_git, requires_java, rmtree)

REL_FILE = "src/main/java/com/example/Catalog.java"
PROJECT = "proj"
MAP = "refactor_lambda_map"
FILTER_MAP = "refactor_lambda_filter_map"
EXTRACT = "refactor_extract_method"
COLLAPSE = "refactor_collapse_ifs_with_and"
ACCEPTED = "kept"

# ---------------------------------------------------------------------------
# Respuestas del LLM simulado
# ---------------------------------------------------------------------------


def stream_version(name, op):
    """Versión con streams de los métodos `xxxAll` del fixture (CC 1 -> 0)."""
    return (f"public List<String> {name}(List<String> input) {{\n"
            f"    return input.stream().map(String::{op})\n"
            f"            .collect(java.util.stream.Collectors.toList());\n"
            f"}}")


TRIM_WITH_STREAMS = stream_version("trimAll", "trim")

UPPER_MORE_COMPLEX = """public List<String> upperAll(List<String> input) {
    List<String> result = new ArrayList<>();
    for (String value : input) {
        if (value != null) {
            if (!value.isEmpty()) {
                result.add(value.toUpperCase());
            } else {
                result.add(value);
            }
        }
    }
    return result;
}"""

STRIP_WITH_OTHER_SIGNATURE = """public List<String> stripAll(List<String> input, boolean deep) {
    return input.stream().map(String::strip).collect(java.util.stream.Collectors.toList());
}"""

# Extract Method que reduce la complejidad total: 6 -> 1 (principal) + 2 (extraído).
REAL_EXTRACT = ("""public int countNonEmpty(List<List<Integer>> rows) {
    int count = 0;
    for (List<Integer> row : rows) {
        count += isNonEmpty(row);
    }
    return count;
}""", ["""private int isNonEmpty(List<Integer> row) {
    if (row != null && !row.isEmpty()) {
        return 1;
    }
    return 0;
}"""])

# Extract Method que solo cambia la complejidad de sitio: 6 -> 0 + 6.
FAKE_EXTRACT = ("""public int countPositive(List<List<Integer>> rows) {
    return countPositiveRows(rows);
}""", ["""private int countPositiveRows(List<List<Integer>> rows) {
    int count = 0;
    for (List<Integer> row : rows) {
        if (row != null) {
            if (row.size() > 0) {
                count++;
            }
        }
    }
    return count;
}"""])

# El mismo método en dos pasos: 6 -> 1 + 3 al extraer y, después, 3 -> 2 en el extraído.
EXTRACT_FIRST = ("""public int countPositive(List<List<Integer>> rows) {
    int count = 0;
    for (List<Integer> row : rows) {
        count += countRow(row);
    }
    return count;
}""", ["""private int countRow(List<Integer> row) {
    if (row != null) {
        if (row.size() > 0) {
            return 1;
        }
    }
    return 0;
}"""])
COLLAPSE_NEXT = """private int countRow(List<Integer> row) {
    if (row != null && row.size() > 0) {
        return 1;
    }
    return 0;
}"""

HTTP_500 = object()  # marca: el LLM responde con un error de servidor


@dataclass
class Call:
    kind: str                 # "batch" (lote JSON) o "single" (un método)
    method: str
    technique: str | None     # None en las peticiones de texto y en las individuales del baseline
    error: str | None         # error del intento anterior que el bucle reenvía al LLM
    attempt: int              # intentos previos para este método y técnica


class FakeRefactorLLM:
    """Responder del servidor falso que actúa como un LLM refactorizador.

    `rewrite(call)` devuelve el método nuevo (str), una tupla (método, [extraídos]),
    None (respuesta inútil) o HTTP_500. Si elige el LLM, la tupla lleva además la técnica que
    dice haber usado. Solo se apoya en lo que cualquier versión del
    bucle tiene que enviar: el código del método o, en lotes, un JSON con `methods`.
    """

    def __init__(self, rewrite, unusable_batches=False):
        self.rewrite = rewrite
        self.unusable_batches = unusable_batches
        self.calls: list[Call] = []

    def __call__(self, request):
        user = request["messages"][-1]["content"]
        batch = batch_payload(user)
        if batch is not None:
            return self._batch(batch)
        free = '"technique" (a short' in request["messages"][0]["content"]   # elige el LLM
        technique = EXTRACT if "response_format" in request and not free else None
        out = self.rewrite(self._record("single", method_name(java_source(user)), technique,
                                        previous_error(user)))
        if out is HTTP_500:
            return Reply(status=500)
        if out is None:
            return "Lo siento, no puedo ayudarte con este método."
        main, new, *declared = out if isinstance(out, tuple) else (out, [])
        if technique or free:
            return json.dumps({"main_method": main, "new_methods": new,
                               **({"technique": declared[0]} if declared else {})})
        return main

    def _batch(self, batch):
        if self.unusable_batches:
            return "Perdona, hoy no puedo responder en JSON."
        refactors = []
        for m in batch["methods"]:
            slot = "alternative" if "alternatives" in m else "technique"
            for technique in ["combined"] if "max_refactorings" in m else m[slot + "s"]:
                call = self._record("batch", method_name(m["signature"]), technique,
                                    m.get("errors", {}).get(technique))
                out = self.rewrite(call)
                if out is HTTP_500:
                    return Reply(status=500)
                if out is None:
                    continue
                main, new, *declared = out if isinstance(out, tuple) else (out, [])
                refactors.append({"id": m["id"], **({slot: technique} if technique != "combined" else {}),
                                  "main_method": main,
                                  "new_methods": new, **({"technique": declared[0]} if declared else {})})
        return json.dumps({"refactors": refactors})

    def _record(self, kind, method, technique, error):
        attempt = sum(1 for c in self.calls if (c.method, c.technique) == (method, technique))
        self.calls.append(Call(kind, method, technique, error, attempt))
        return self.calls[-1]

    def methods_requested(self):
        return {c.method for c in self.calls}


def batch_payload(text):
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("methods"), list) else None


def previous_error(text):
    """Error del intento anterior en una petición individual (va detrás del código)."""
    return text.rpartition("```")[2].strip() or None


def java_source(text):
    match = re.search(r"```java\s*\n(.*?)```", text, re.S)
    return match.group(1) if match else text


def method_name(code):
    for line in code.splitlines():
        stripped = line.strip()
        if stripped.startswith(("@", "//", "/*", "*")):
            continue
        match = re.search(r"(\w+)\s*\(", stripped)
        if match:
            return match.group(1)
    raise AssertionError(f"no se reconoce ningún método en:\n{code}")


def fenced(code):
    return f"```java\n{code}\n```"


# ---------------------------------------------------------------------------
# Arnés
# ---------------------------------------------------------------------------


def method_block(text, name):
    """Texto completo de un método del fixture (de la firma a su llave de cierre)."""
    lines = text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if re.search(rf"\b{name}\s*\(", line)
                 and "public" in line)
    depth = 0
    for end in range(start, len(lines)):
        depth += lines[end].count("{") - lines[end].count("}")
        if depth == 0 and "{" in "".join(lines[start:end + 1]):
            return "".join(lines[start:end + 1])
    raise AssertionError(f"método {name} sin cerrar")


class LoopHarness:
    """Proyecto de ejemplo, copia de trabajo y LLM simulado para ejecutar el bucle. La
    configuración llega por variables de entorno, como en una ejecución real."""

    def __init__(self, root: Path, add_cleanup, rewrite, labels, unusable_batches=False):
        self.root = root
        self.projects = root / "projects"
        self.project_file = self.projects / PROJECT / REL_FILE
        shutil.copytree(FIXTURES / "refactor_project", self.projects / PROJECT)
        self.original = self.project_file.read_text(encoding="utf-8")
        self.work = root / "work"
        self.log = root / "refactor_log.jsonl"
        self.dataset = root / "classified.csv"
        self.rows = []
        self.lines = {}
        for name, techniques in labels.items():
            self.add_row(line_of(self.project_file, f" {name}("), techniques, name)
        self.llm = FakeRefactorLLM(rewrite, unusable_batches)
        self.server = FakeLLMServer(self.llm).start()
        add_cleanup(self.server.stop)

    def add_row(self, line, techniques, name=None):
        self.lines[line] = name or f"line{line}"
        self.rows.append({"project": PROJECT, "file": REL_FILE, "method_start_line": line,
                          **{t: int(t in techniques) for t in TARGETS}})

    def run(self, *cli_args, mode="stream", cyclo_penalty=1.0, **settings):
        pd.DataFrame(self.rows).to_csv(self.dataset, index=False)
        env = {
            "DATA_DIR": self.root, "PROJECTS_DIR": self.projects, "WORK_DIR": self.work,
            "CLASSIFIED_DATASET": self.dataset, "LLM_BASE_URL": self.server.base_url,
            "REFACTOR_MODE": mode, "REFACTOR_CYCLO_PENALTY": cyclo_penalty,
            "REFACTOR_BATCH_RETRIES": 2, "REFACTOR_STREAM_FALLBACK": 1,
            "REFACTOR_BATCH_MAX_METHODS": 3, "REFACTOR_BATCH_OUTPUT_BUDGET": 10 ** 6, **settings,
        }
        argv = ["refactor_loop.py", "--quiet", *cli_args]
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(rl.ast, "JAVA_ANALYZER_JAR", str(JAR)))
            stack.enter_context(mock.patch.dict("os.environ", {k: str(v) for k, v in env.items()}))
            stack.enter_context(mock.patch("time.sleep"))  # esperas entre reintentos
            stack.enter_context(mock.patch.object(sys, "argv", argv))
            self.output = stack.enter_context(captured_output())
            self.llm.calls.clear()
            rl.main()
        return self

    # --- Observaciones -------------------------------------------------------

    @property
    def work_repo(self) -> Path:
        return self.work / PROJECT

    def work_text(self) -> str:
        return (self.work_repo / REL_FILE).read_text(encoding="utf-8")

    def entries(self, log=None) -> list[dict]:
        log = log or self.log
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def events(self, event) -> list[dict]:
        return [e for e in self.entries() if e.get("event") == event]

    def method_entries(self, name) -> list[dict]:
        return [e for e in self.entries() if self.lines.get(e.get("start_line")) == name]

    def status(self, name) -> str | None:
        statuses = [e["status"] for e in self.method_entries(name) if "status" in e]
        return statuses[-1] if statuses else None

    def refactor_commits(self) -> list[str]:
        return [s for s in commit_subjects(self.work_repo) if s.startswith("refactor")]


class HarnessMixin:
    """Un arnés nuevo por test (para escenarios con varias ejecuciones encadenadas)."""

    def harness(self, rewrite, labels, **kwargs) -> LoopHarness:
        root = self.tmp / f"run{len(list(self.tmp.iterdir()))}"
        root.mkdir()
        return LoopHarness(root, self.addCleanup, rewrite, labels, **kwargs)


class SharedRunsTestCase(unittest.TestCase):
    """Ejecuciones hechas una sola vez por clase y compartidas por sus tests (cada
    ejecución arranca varias JVM, así que repetirlas por test haría la suite lenta)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp(prefix="tfm_loop_"))
        cls.addClassCleanup(rmtree, cls.tmp)

    @classmethod
    def shared_run(cls, name, rewrite, labels, **run_options) -> LoopHarness:
        root = cls.tmp / name
        root.mkdir()
        return LoopHarness(root, cls.addClassCleanup, rewrite, labels).run(**run_options)


def score(entry, penalty):
    """Puntuación documentada: S = ΔCC − λ·max(0, ΔCyclo)."""
    d_cc = entry["base_cc"] - entry["candidate_cc"]
    d_cyclo = entry["candidate_cyclo"] - entry["base_cyclo"]
    return d_cc - penalty * max(0, d_cyclo)


# ---------------------------------------------------------------------------
# Escenarios
# ---------------------------------------------------------------------------

MIXED_LABELS = {"trimAll": [MAP], "upperAll": [MAP], "lowerAll": [MAP], "stripAll": [MAP],
                "untouched": []}
REJECTED = ("upperAll", "lowerAll", "stripAll")


def mixed_rewrite(call):
    return {
        # en modo texto llega con fences de Markdown, como hacen muchos modelos
        "trimAll": fenced(TRIM_WITH_STREAMS) if call.kind == "single" else TRIM_WITH_STREAMS,
        "upperAll": UPPER_MORE_COMPLEX,
        "lowerAll": None,
        "stripAll": STRIP_WITH_OTHER_SIGNATURE,
    }.get(call.method)


@requires_java
@requires_git
class DecisionTests(SharedRunsTestCase):
    """Un mismo proyecto con un candidato bueno, uno peor, uno inútil y uno que cambia la
    firma, ejecutado en modo stream y en modo batch."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.runs = {mode: cls.shared_run(mode, mixed_rewrite, MIXED_LABELS, mode=mode)
                    for mode in ("stream", "batch")}

    def test_a_better_candidate_is_applied_and_committed(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                self.assertEqual(run.status("trimAll"), ACCEPTED)
                self.assertEqual(method_block(run.work_text(), "trimAll").strip(),
                                 TRIM_WITH_STREAMS.replace("\n", "\n    ").strip())
                self.assertNotIn("```", run.work_text())
                commits = run.refactor_commits()
                self.assertEqual(len(commits), 1)
                self.assertIn("lambda_map", commits[0])
                self.assertIn("trimAll", commits[0])
                self.assertTrue(is_clean(run.work_repo))

    def test_rejected_candidates_leave_no_trace(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                self.assertEqual(run.status("upperAll"), "keep_original")
                for name in REJECTED:
                    self.assertNotEqual(run.status(name), ACCEPTED, name)
                    self.assertIn(method_block(run.original, name), run.work_text(), name)

    def test_the_original_project_is_never_modified(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                self.assertEqual(run.project_file.read_text(encoding="utf-8"), run.original)

    def test_methods_without_technique_never_reach_the_llm(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                self.assertNotIn("untouched", run.llm.methods_requested())
                self.assertEqual(run.status("untouched"), "no_technique")

    def test_every_labelled_method_gets_a_final_status(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                for name in MIXED_LABELS:
                    self.assertIsNotNone(run.status(name), name)

    def test_logged_scores_follow_the_documented_formula(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                candidates = [e for e in run.entries() if e.get("valid") is True and "score" in e]
                self.assertTrue(candidates)
                for entry in candidates:
                    self.assertAlmostEqual(entry["score"], score(entry, 1.0), places=3)
                accepted = [e for e in run.entries() if e.get("status") == ACCEPTED]
                self.assertTrue(all(e["score"] > 0 for e in accepted))

    def test_only_applied_candidates_are_flagged_as_kept(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                flagged = {run.lines[e["start_line"]] for e in run.entries() if e.get("kept") is True}
                applied = {name for name in MIXED_LABELS if run.status(name) == ACCEPTED}
                self.assertEqual(flagged, applied)

    def test_every_log_entry_says_what_it_is(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                entries = run.entries()
                self.assertTrue(all(e.get("event") in refactor_log.EVENTS for e in entries))
                self.assertTrue(all(e.get("schema_version") == refactor_log.SCHEMA_VERSION
                                    for e in entries))
                header = entries[0]
                self.assertEqual(header["event"], refactor_log.RUN_CONFIG)
                self.assertEqual((header["cyclo_penalty"], header["mode"]), (1.0, mode))

    def test_an_accepted_refactor_is_one_candidate_and_one_decision(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                entries = run.method_entries("trimAll")
                candidates = [e for e in entries if e["event"] == refactor_log.CANDIDATE]
                decisions = [e for e in entries if e["event"] == refactor_log.DECISION]
                self.assertEqual(len(candidates), 1)
                self.assertEqual(len(decisions), 1)
                self.assertNotIn("candidate_cc", decisions[0])
                self.assertEqual(decisions[0]["chosen_cc"], candidates[0]["candidate_cc"])

    def test_the_log_summary_counts_each_candidate_once(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                summary = refactor_log.summarize(run.entries())
                # trimAll y upperAll dan candidatos válidos; lowerAll no da código y
                # stripAll cambia la firma.
                self.assertEqual(summary["valid_candidate_rows"], 2)
                self.assertEqual(summary["rows_with_candidate_cc"], 2)
                # Los que fallan se reintentan (dos veces) y cada intento deja su fila; en
                # batch hay además un último intento individual.
                invalid = summary["invalid_candidate_rows"]
                self.assertEqual(invalid, {"stream": 2 * 3, "batch": 2 * 4}[mode])
                self.assertEqual(summary["status_kept"], 1)
                self.assertEqual(summary["methods"], len(MIXED_LABELS))

    def test_every_request_to_the_llm_is_logged(self):
        for mode, run in self.runs.items():
            with self.subTest(mode=mode):
                calls = [e for e in run.entries() if e["event"] == refactor_log.LLM_CALL]
                self.assertEqual(len(calls), len(run.server.requests))
                self.assertTrue(all(e["ok"] for e in calls))

    def test_stream_and_batch_reach_the_same_result(self):
        stream, batch = self.runs["stream"], self.runs["batch"]
        self.assertEqual(stream.work_text(), batch.work_text())
        for name in MIXED_LABELS:
            self.assertEqual(stream.status(name), batch.status(name), name)

    def test_stream_and_batch_retry_and_log_in_the_same_way(self):
        def attempts(run, name):
            """Cada intento: petición (inicial o reintento), resultado y motivo."""
            return [(e["origin"].endswith("_retry"), e["valid"], e.get("reason"))
                    for e in run.method_entries(name)
                    if e["event"] == refactor_log.CANDIDATE and e["origin"] != "stream_fallback"]

        stream, batch = self.runs["stream"], self.runs["batch"]
        for name in ("trimAll", "upperAll", "stripAll"):
            self.assertEqual(attempts(stream, name), attempts(batch, name), name)
        self.assertEqual([retry for retry, _valid, _reason in attempts(stream, "stripAll")],
                         [False, True, True])
        fields = [{e["event"]: set(e) - {"retry", "methods", "start_lines", "technique", "file",
                                         "start_line", "signature", "tokens"}
                   for e in run.entries()} for run in (stream, batch)]
        self.assertEqual(*fields)


@requires_java
@requires_git
class ExtractMethodTests(SharedRunsTestCase):
    """En Extract Method la complejidad de los métodos extraídos cuenta en el total."""

    @staticmethod
    def rewrite(call):
        return {"countNonEmpty": REAL_EXTRACT, "countPositive": FAKE_EXTRACT}.get(call.method)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # countNonEmpty: ΔCC = 3 y ΔCyclo = +1 -> S = 2 con λ = 1 y S = −2 con λ = 5.
        cls.lenient = cls.shared_run("lenient", cls.rewrite,
                                     {"countNonEmpty": [EXTRACT], "countPositive": [EXTRACT]},
                                     cyclo_penalty=1)
        cls.strict = cls.shared_run("strict", cls.rewrite, {"countNonEmpty": [EXTRACT]},
                                    cyclo_penalty=5)

    def test_complexity_moved_to_a_helper_is_not_a_reduction(self):
        run = self.lenient
        self.assertEqual(run.status("countPositive"), "keep_original")
        self.assertIn(method_block(run.original, "countPositive"), run.work_text())
        self.assertNotIn("countPositiveRows", run.work_text())

    def test_a_real_extraction_is_applied_with_its_helpers(self):
        run = self.lenient
        self.assertEqual(run.status("countNonEmpty"), ACCEPTED)
        self.assertIn("private int isNonEmpty(List<Integer> row)", run.work_text())
        kept = [e for e in run.method_entries("countNonEmpty") if e.get("status") == ACCEPTED]
        self.assertEqual((kept[0]["base_cc"], kept[0]["chosen_cc"]), (6, 3))

    def test_rescoring_a_log_reproduces_a_run_with_another_lambda(self):
        def accepted(run, penalty):
            return {run.lines[k[2]] for k in lambda_rescoring.decisions_for(run.entries(), penalty)}

        def applied(run):
            return {name for name in run.lines.values() if run.status(name) == ACCEPTED}

        self.assertEqual(accepted(self.lenient, 1), applied(self.lenient))
        self.assertEqual(accepted(self.lenient, 5), applied(self.strict))
        self.assertEqual(accepted(self.strict, 1), {"countNonEmpty"})

    def test_the_cyclomatic_penalty_can_reject_a_refactor(self):
        self.assertEqual(self.strict.status("countNonEmpty"), "keep_original")
        self.assertIn(method_block(self.strict.original, "countNonEmpty"), self.strict.work_text())


@requires_java
@requires_git
class AddedCodeTests(HarnessMixin, TempDirTestCase):
    """Todo el código que añade un candidato cuenta, sea cual sea la técnica (#1)."""

    def test_helpers_count_for_every_technique(self):
        main, helpers = FAKE_EXTRACT
        answers = {"stream": main + "\n\n" + helpers[0],   # dos declaraciones en el texto
                   "batch": (main, helpers)}                # new_methods en una técnica lambda
        for mode, answer in answers.items():
            with self.subTest(mode=mode):
                run = self.harness(lambda call: answer, {"countPositive": [MAP]}).run(mode=mode)
                self.assertEqual(run.status("countPositive"), "keep_original")
                candidate, = [e for e in run.events("candidate") if e["valid"]]
                self.assertEqual((candidate["main_cc"], candidate["extracted_cc"],
                                  candidate["candidate_cc"]), (0, 6, 6))
                self.assertEqual(candidate["new_method_count"], 1)
                self.assertNotIn("countPositiveRows", run.work_text())

    def test_an_added_method_that_cannot_be_measured_invalidates_the_candidate(self):
        main, helpers = REAL_EXTRACT
        cases = {"no es un método": "int notAMethod = 0;",
                 "ya existe en la clase": "private int untouched(int b) { return b; }"}
        for label, extra in cases.items():
            with self.subTest(case=label):
                run = self.harness(lambda call: (main, helpers + [extra]),
                                   {"countNonEmpty": [EXTRACT]}).run()
                self.assertEqual(run.status("countNonEmpty"), "no_valid_candidate")
                self.assertFalse(any(e["valid"] for e in run.events("candidate")))
                self.assertRegex(run.events("candidate")[0]["reason"], "métodos nuevos|ya existen")

    def test_a_candidate_cannot_damage_the_rest_of_the_class(self):
        # Cierra la clase antes de tiempo: parsea, pero el resto de métodos cambian de clase.
        broken = TRIM_WITH_STREAMS + "\n}\nclass Rest {"
        run = self.harness(lambda call: broken, {"trimAll": [MAP]}).run()
        self.assertEqual(run.status("trimAll"), "no_valid_candidate")
        self.assertEqual(run.work_text(), run.original)

    def test_methods_of_the_same_file_do_not_interfere_across_batches(self):
        # Con lotes de 3, el 4.º método se prepara antes de aplicar los otros tres, que
        # cambian las líneas del fichero.
        names = {"trimAll": "trim", "upperAll": "toUpperCase", "lowerAll": "toLowerCase",
                 "stripAll": "strip"}
        run = self.harness(lambda call: stream_version(call.method, names[call.method]),
                           {name: [MAP] for name in names}).run(mode="batch")
        self.assertEqual({name: run.status(name) for name in names},
                         dict.fromkeys(names, ACCEPTED))
        self.assertEqual(len(run.llm.calls), 4)   # ni reintentos ni fallback


@requires_java
@requires_git
class RobustnessTests(HarnessMixin, TempDirTestCase):
    """Reanudación, dry-run y recuperación ante respuestas defectuosas del LLM."""

    def test_dry_run_leaves_no_trace(self):
        run = self.harness(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]}).run("--dry-run")
        self.assertEqual(run.work_text(), run.original)
        self.assertEqual(run.refactor_commits(), [])
        self.assertTrue(is_clean(run.work_repo))

    def test_resume_skips_settled_methods_and_retries_failed_ones(self):
        llm_down = {"value": True}

        def rewrite(call):
            if call.method == "countNonEmpty":
                return HTTP_500 if llm_down["value"] else REAL_EXTRACT
            return TRIM_WITH_STREAMS

        run = self.harness(rewrite, {"trimAll": [MAP], "countNonEmpty": [EXTRACT]}).run()
        self.assertEqual(run.status("trimAll"), ACCEPTED)
        self.assertNotEqual(run.status("countNonEmpty"), ACCEPTED)
        self.assertIn(method_block(run.original, "countNonEmpty"), run.work_text())

        llm_down["value"] = False
        run.run()
        self.assertEqual(run.llm.methods_requested(), {"countNonEmpty"})
        self.assertEqual(run.status("countNonEmpty"), ACCEPTED)
        self.assertEqual(len(run.refactor_commits()), 2)

    def test_the_limit_only_counts_pending_methods_with_a_technique(self):
        for mode in ("stream", "batch"):
            with self.subTest(mode=mode):
                run = self.harness(lambda call: stream_version(call.method, "trim"),
                                   {"untouched": [], "trimAll": [MAP], "upperAll": [MAP],
                                    "lowerAll": [MAP]})
                requested = []
                for _ in range(3):
                    run.run("--limit", "1", mode=mode)
                    requested.append(run.llm.methods_requested())
                self.assertEqual(requested, [{"trimAll"}, {"upperAll"}, {"lowerAll"}])
                self.assertEqual(run.status("untouched"), "no_technique")

    def test_retries_send_the_error_back_to_the_llm(self):
        def rewrite(call):
            return None if call.attempt == 0 else TRIM_WITH_STREAMS

        for mode in ("stream", "batch"):
            with self.subTest(mode=mode):
                run = self.harness(rewrite, {"trimAll": [MAP]}).run(mode=mode)
                self.assertEqual(run.status("trimAll"), ACCEPTED)
                self.assertEqual([bool(c.error) for c in run.llm.calls], [False, True])
                self.assertEqual([e["retry"] for e in run.events("llm_call")], [False, True])

    def test_methods_not_found_are_not_logged_as_valid(self):
        for mode in ("stream", "batch"):
            with self.subTest(mode=mode):
                run = self.harness(lambda call: TRIM_WITH_STREAMS, {})
                run.add_row(999, [MAP], "missing")
                run.run(mode=mode)
                missing = run.method_entries("missing")
                self.assertEqual([e["status"] for e in missing], ["not_found"])
                self.assertIsNot(missing[0].get("valid"), True)

    def test_each_recommended_technique_is_retried(self):
        """La técnica que falla se reintenta aunque la otra del método haya ido bien (#13)."""
        def rewrite(call):
            if call.technique == FILTER_MAP and call.attempt == 0:
                return None
            return TRIM_WITH_STREAMS

        run = self.harness(rewrite, {"trimAll": [MAP, FILTER_MAP]}).run(mode="batch")
        self.assertEqual([(c.technique, bool(c.error)) for c in run.llm.calls],
                         [(MAP, False), (FILTER_MAP, False), (FILTER_MAP, True)])
        candidates = [(e["technique"], e["origin"], e["valid"]) for e in run.events("candidate")]
        self.assertCountEqual(candidates, [(MAP, "batch", True), (FILTER_MAP, "batch", False),
                                           (FILTER_MAP, "batch_retry", True)])
        self.assertEqual(run.status("trimAll"), ACCEPTED)

    def test_the_individual_fallback_only_repeats_the_failed_technique(self):
        def rewrite(call):
            if call.technique == FILTER_MAP and call.kind == "batch":
                return "public List<String> trimAll(List<String> input) { return input"
            return TRIM_WITH_STREAMS

        run = self.harness(rewrite, {"trimAll": [MAP, FILTER_MAP], "upperAll": []})
        run.run(mode="batch")
        self.assertEqual(sum(c.technique == MAP for c in run.llm.calls), 1)
        self.assertEqual([c.kind for c in run.llm.calls if c.technique != MAP],
                         ["batch", "batch", "batch", "single"])
        valid = [(e["technique"], e["origin"]) for e in run.events("candidate") if e["valid"]]
        self.assertCountEqual(valid, [(MAP, "batch"), (FILTER_MAP, "stream_fallback")])
        self.assertEqual(len(run.events("decision")), 2)   # una por método

    def test_a_technique_that_never_works_does_not_block_the_method(self):
        def rewrite(call):
            return TRIM_WITH_STREAMS if call.technique == MAP else "nada"

        run = self.harness(rewrite, {"trimAll": [MAP, FILTER_MAP]}).run(mode="batch")
        self.assertEqual(run.status("trimAll"), ACCEPTED)

    def test_logged_tokens_match_what_the_provider_reports(self):
        """Todas las llamadas (lote, reintentos, individuales) suman, y solo una vez (#14)."""
        def rewrite(call):
            if call.method == "upperAll":
                return None if call.kind == "batch" else stream_version("upperAll", "toUpperCase")
            return stream_version(call.method, "trim")

        for mode in ("stream", "batch"):
            with self.subTest(mode=mode):
                run = self.harness(rewrite, {"trimAll": [MAP], "upperAll": [MAP], "lowerAll": [MAP]})
                run.run(mode=mode)
                calls = run.events("llm_call")
                self.assertEqual(len(calls), len(run.server.requests))
                self.assertEqual({(e["prompt_tokens"], e["completion_tokens"], e["tokens"])
                                  for e in calls}, {(10, 5, 15)})
                summary = refactor_log.summarize(run.entries())
                self.assertEqual(summary["llm_tokens"], 15 * len(run.server.requests))
                self.assertEqual(summary["llm_prompt_tokens"], 10 * len(run.server.requests))
                # en un lote los tokens no se pueden atribuir a un candidato
                for e in run.events("candidate"):
                    self.assertEqual("tokens" in e, e["origin"].startswith("stream") and e["valid"])

    def test_truncated_output_is_not_repaired(self):
        truncated = TRIM_WITH_STREAMS[:TRIM_WITH_STREAMS.rindex("}")]
        run = self.harness(lambda call: truncated, {"trimAll": [MAP]}).run()
        self.assertNotEqual(run.status("trimAll"), ACCEPTED)
        self.assertIn("no parsea", run.events("candidate")[0]["reason"])

    def test_an_answer_with_the_wrong_types_is_rejected(self):
        for answer in ({"main_method": ["x"]}, {"main_method": TRIM_WITH_STREAMS, "new_methods": [{}]},
                       {"main_method": TRIM_WITH_STREAMS, "new_methods": "x"}):
            with self.subTest(answer=answer):
                run = self.harness(None, {"trimAll": [EXTRACT]})
                run.server.responder = lambda request: json.dumps(answer)
                run.run()
                self.assertEqual(run.status("trimAll"), "no_valid_candidate")
                self.assertIn("formato", run.events("candidate")[0]["reason"])

    def test_the_status_tells_no_answer_from_a_bad_answer(self):
        for mode in ("stream", "batch"):
            for answer, status in ((HTTP_500, "llm_error"), (None, "no_valid_candidate")):
                with self.subTest(mode=mode, status=status):
                    run = self.harness(lambda call: answer, {"trimAll": [EXTRACT]})
                    if answer is None:
                        run.server.responder = lambda request: json.dumps({"main_method": "", "refactors": []})
                    run.run(mode=mode)
                    self.assertEqual(run.status("trimAll"), status)

    def test_a_missing_dataset_is_an_error(self):
        run = self.harness(None, {"trimAll": [MAP]})
        with self.assertRaisesRegex(SystemExit, "dataset clasificado"):
            run.run(CLASSIFIED_DATASET=self.tmp / "no_existe.csv")
        self.assertFalse(run.work.exists())

    def test_a_truncated_batch_is_split_and_the_reason_logged(self):
        """Repetir el mismo lote se volvería a truncar: se parte (#12)."""
        run = self.harness(lambda call: stream_version(call.method, "trim"),
                           {"trimAll": [MAP], "upperAll": [MAP]})
        answer = run.llm.__call__

        def responder(request):
            batch = batch_payload(request["messages"][-1]["content"])
            if len(batch["methods"]) > 1:
                return Reply(content='{"refactors": [{"id": 0', finish_reason="length")
            return answer(request)
        run.server.responder = responder
        run.run(mode="batch")
        calls = run.events("llm_call")
        self.assertEqual([(e["methods"], e["ok"]) for e in calls], [(2, False), (1, True), (1, True)])
        self.assertIn("finish_reason=length", calls[0]["reason"])
        self.assertEqual({run.status(m) for m in ("trimAll", "upperAll")}, {ACCEPTED})

    def test_an_endpoint_without_key_only_gives_a_warning(self):
        run = self.harness(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]})
        with mock.patch.dict("os.environ", {"LLM_API_KEY": ""}):
            run.run()
        self.assertEqual(run.status("trimAll"), ACCEPTED)
        self.assertIn("LLM_API_KEY", run.output.getvalue())
        self.assertNotIn("authorization", run.server.requests[0]["headers"])

    def test_unusable_responses_also_count_their_tokens(self):
        run = self.harness(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]},
                           unusable_batches=True).run(mode="batch")
        failed = [e for e in run.events("llm_call") if not e["ok"]]
        self.assertTrue(failed)
        self.assertEqual({e["tokens"] for e in failed}, {15})

    def test_unusable_batch_responses_fall_back_to_single_requests(self):
        run = self.harness(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]},
                           unusable_batches=True).run(mode="batch")
        self.assertEqual(run.status("trimAll"), ACCEPTED)
        self.assertIn("single", {c.kind for c in run.llm.calls})


@requires_java
@requires_git
class ConcurrencyTests(HarnessMixin, TempDirTestCase):
    """Con varias peticiones a la vez el resultado es el mismo y se tarda menos (#46)."""

    NAMES = {"trimAll": "trim", "upperAll": "toUpperCase", "lowerAll": "toLowerCase", "stripAll": "strip"}

    def test_same_result_in_less_time(self):
        def rewrite(call):
            threading.Event().wait(0.5)       # el arnés anula time.sleep
            if call.method == "upperAll" and call.attempt == 0:
                return "nada"                 # el reintento también va en paralelo
            return stream_version(call.method, self.NAMES[call.method])

        results, seconds = [], []
        for concurrency in (1, 4):
            run = self.harness(rewrite, {name: [MAP] for name in self.NAMES})
            start = time.perf_counter()
            run.run(REFACTOR_LLM_CONCURRENCY=concurrency)
            seconds.append(time.perf_counter() - start)
            decisions = [{k: v for k, v in e.items() if k != "timestamp"} for e in run.events("decision")]
            results.append((run.work_text(), run.refactor_commits(), decisions))
        self.assertEqual(*results)
        self.assertEqual(len(results[0][1]), 4)
        # 5 peticiones: 2,5 s de una en una; 1 s con cuatro a la vez (hay un reintento)
        self.assertLess(seconds[1], seconds[0] - 1)

    def test_two_methods_cannot_add_the_same_helper(self):
        """Los dos se generan a partir del mismo fichero, pero el segundo ya no cabe."""
        helper = "private String clean(String s) { return s.trim(); }"

        def rewrite(call):
            if call.method == "upperAll" and call.kind == "single":
                return stream_version("upperAll", "toUpperCase")
            return (stream_version(call.method, "trim").replace("String::trim", "this::clean"), [helper])

        run = self.harness(rewrite, {"trimAll": [EXTRACT], "upperAll": [EXTRACT, MAP]})
        run.llm.rewrite = lambda call: (rewrite(call) if call.technique == EXTRACT
                                        else stream_version("upperAll", "toUpperCase"))
        run.run(mode="batch")
        self.assertEqual(run.work_text().count("String clean("), 1)
        self.assertEqual((run.status("trimAll"), run.status("upperAll")), (ACCEPTED, ACCEPTED))
        rejected = [e["reason"] for e in run.events("candidate") if not e["valid"]]
        self.assertEqual(len(rejected), 1)
        self.assertRegex(rejected[0], "otro método del fichero.*ya existen.*clean")


@requires_java
@requires_git
class BaselineTests(HarnessMixin, TempDirTestCase):
    """REFACTOR_STRATEGY=baseline: el LLM decide cómo refactorizar (#27)."""

    LABELS = {"trimAll": [MAP], "countNonEmpty": [EXTRACT, MAP], "lowerAll": []}

    @staticmethod
    def rewrite(call):
        if call.method == "trimAll":
            return stream_version("trimAll", "trim"), [], "Stream map"
        if call.technique == "alternative_2" or (call.technique is None and call.attempt == 1):
            return (*REAL_EXTRACT, "Extract Method, guard clauses")
        return "nada", [], "Extract Method"

    def test_same_methods_and_number_of_candidates_without_naming_techniques(self):
        for mode in ("batch", "stream"):
            with self.subTest(mode=mode):
                run = self.harness(self.rewrite, self.LABELS)
                run.run(mode=mode, REFACTOR_STRATEGY="baseline", REFACTOR_BATCH_RETRIES=0,
                        REFACTOR_STREAM_FALLBACK=0)
                self.assertEqual([c.method for c in run.llm.calls], ["trimAll", "countNonEmpty", "countNonEmpty"])
                sent = json.dumps(run.server.requests[-1]["json"]["messages"]).lower()
                for hint in ("extract method", "collapse", "stream(", "lambda", "&&", "refactor_"):
                    self.assertNotIn(hint, sent)

                self.assertEqual(run.status("lowerAll"), "no_technique")
                [accepted] = [e for e in run.method_entries("countNonEmpty") if e.get("status") == ACCEPTED]
                self.assertEqual((accepted["technique"], accepted["declared_technique"], accepted["recommended"]),
                                 ("alternative_2", "Extract Method, guard clauses", [EXTRACT, MAP]))
                self.assertEqual((accepted["base_cc"], accepted["chosen_cc"]), (6, 3))
                self.assertIn("private int isNonEmpty", run.work_text())
                [invalid] = [e for e in run.events("candidate") if not e["valid"]]
                self.assertEqual((invalid["technique"], invalid["declared_technique"]),
                                 ("alternative_1", "Extract Method"))
                self.assertTrue(all(s.startswith("refactor: baseline CC ") for s in run.refactor_commits()))

    def test_a_rejected_alternative_is_retried_with_its_error(self):
        def rewrite(call):
            return (stream_version("trimAll", "trim"), [], "map") if call.error else (UPPER_MORE_COMPLEX[:-1], [], "map")

        for mode in ("batch", "stream"):
            with self.subTest(mode=mode):
                run = self.harness(rewrite, {"trimAll": [MAP]})
                run.run(mode=mode, REFACTOR_STRATEGY="baseline")
                self.assertEqual(run.status("trimAll"), ACCEPTED)
                self.assertEqual(len(run.llm.calls), 2)
                self.assertIn("no parsea", run.llm.calls[1].error)

    def test_it_does_not_continue_a_log_of_the_other_strategy(self):
        run = self.harness(self.rewrite, self.LABELS)
        run.run(REFACTOR_STRATEGY="baseline")
        with self.assertRaisesRegex(SystemExit, "estrategia: baseline en el log, recommended ahora"):
            run.run()


@requires_java
@requires_git
class StepsTests(HarnessMixin, TempDirTestCase):
    """REFACTOR_MAX_STEPS: seguir mientras quede código complejo, o pedirlo todo de una vez (#29)."""

    @staticmethod
    def rewrite(call):
        return COLLAPSE_NEXT if call.method == "countRow" else EXTRACT_FIRST

    def test_it_continues_with_the_extracted_method(self):
        for mode in ("batch", "stream"):
            with self.subTest(mode=mode):
                run = self.harness(self.rewrite, {"countPositive": [EXTRACT]})
                run.run(mode=mode, CC_THRESHOLD=2, REFACTOR_MAX_STEPS=5)
                self.assertEqual([c.method for c in run.llm.calls], ["countPositive", "countRow"])
                [decision] = run.events("decision")
                self.assertEqual({k: decision[k] for k in ("status", "technique", "steps", "techniques", "base_cc",
                                                           "chosen_cc", "chosen_max_cc", "chosen_cyclo", "score")},
                                 {"status": ACCEPTED, "technique": EXTRACT, "steps": 2,
                                  "techniques": [EXTRACT, COLLAPSE], "base_cc": 6, "chosen_cc": 3,
                                  "chosen_max_cc": 2, "chosen_cyclo": 5, "score": 2.0})
                first, second = run.events("candidate")
                self.assertNotIn("step", first)
                self.assertEqual((second["step"], second["target"], second["base_cc"], second["candidate_cc"]),
                                 (2, "countRow(List<Integer>)", 3, 2))
                self.assertEqual(second["signature"], first["signature"])
                self.assertEqual([e.get("step") for e in run.events("llm_call")], [None, 2])
                # un solo commit con los dos pasos
                [subject] = run.refactor_commits()
                self.assertIn("refactor: extract_method+collapse_ifs_with_and CC 6->3 ", subject)
                self.assertIn("row != null && row.size() > 0", run.work_text())

    def test_it_stops_at_the_threshold_the_limit_or_without_improvement(self):
        same = EXTRACT_FIRST[1][0]
        for name, settings, helper, calls in (
                ("ya no hay código complejo", {"CC_THRESHOLD": 3, "REFACTOR_MAX_STEPS": 5}, COLLAPSE_NEXT, 1),
                ("límite de pasos", {"CC_THRESHOLD": 2, "REFACTOR_MAX_STEPS": 1}, COLLAPSE_NEXT, 1),
                ("el paso no mejora", {"CC_THRESHOLD": 2, "REFACTOR_MAX_STEPS": 5}, same, 2)):
            with self.subTest(name):
                run = self.harness(lambda call: helper if call.method == "countRow" else EXTRACT_FIRST,
                                   {"countPositive": [EXTRACT]})
                run.run(**settings)
                self.assertEqual(len(run.llm.calls), calls)
                [decision] = run.events("decision")
                self.assertEqual((decision["chosen_cc"], decision.get("steps", 1)), (4, 1))
                self.assertEqual([e["kept"] for e in run.events("candidate")], [True, False][:calls])
                self.assertEqual(len(run.refactor_commits()), 1)

    def test_the_cyclomatic_limit_applies_to_the_whole_method(self):
        """Ciclomática 4 -> 5 en el primer paso y -> 6 en el segundo: +50 % sobre el original,
        aunque solo sea un +33 % del método extraído."""
        longer = COLLAPSE_NEXT.replace("row.size() > 0", "row.size() > 0 && row.size() < 99")
        for limit, steps in ((40, 1), (60, 2)):
            with self.subTest(limit=limit):
                run = self.harness(lambda call: longer if call.method == "countRow" else EXTRACT_FIRST,
                                   {"countPositive": [EXTRACT]})
                run.run(CC_THRESHOLD=2, REFACTOR_MAX_STEPS=2, REFACTOR_CYCLO_PENALTY=0,
                        REFACTOR_MAX_CYCLO_DELTA_PCT=limit)
                self.assertEqual(run.events("decision")[0]["steps"], steps)

    def test_a_step_that_no_longer_fits_is_left_out(self):
        """Otro método del fichero ha añadido entretanto un método con el mismo nombre."""
        filled = "private int isNonEmpty(List<Integer> row) { return row != null && row.size() > 0 ? 1 : 0; }"

        def rewrite(call):
            if call.method == "countNonEmpty":
                return REAL_EXTRACT
            if call.method == "countRow":
                return "private int countRow(List<Integer> row) { return isNonEmpty(row); }\n" + filled
            return EXTRACT_FIRST

        run = self.harness(rewrite, {"countNonEmpty": [EXTRACT], "countPositive": [EXTRACT]})
        run.run(mode="batch", CC_THRESHOLD=2, REFACTOR_MAX_STEPS=5, REFACTOR_CYCLO_PENALTY=0)
        _first, decision = run.events("decision")
        self.assertEqual((decision["status"], decision["steps"], decision["chosen_cc"]), (ACCEPTED, 1, 4))
        self.assertEqual(run.work_text().count("int isNonEmpty("), 1)

    def test_combined_asks_once_for_every_technique(self):
        both = EXTRACT_FIRST[0], [COLLAPSE_NEXT], "extract_method, collapse_ifs_with_and"
        for mode in ("batch", "stream"):
            with self.subTest(mode=mode):
                run = self.harness(lambda call: both, {"countPositive": [EXTRACT, COLLAPSE]})
                run.run(mode=mode, CC_THRESHOLD=1, REFACTOR_MAX_STEPS=3, REFACTOR_STRATEGY="combined")
                self.assertEqual(len(run.llm.calls), 1)
                sent = json.dumps(run.server.requests[-1]["json"]["messages"]).lower()
                for expected in ("extract", "collapse", "3"):
                    self.assertIn(expected, sent)
                [decision] = run.events("decision")
                self.assertEqual((decision["technique"], decision["declared_technique"], decision["chosen_cc"],
                                  decision["recommended"]), ("combined", both[2], 3, [EXTRACT, COLLAPSE]))
                self.assertIn("refactor: combined CC 6->3 ", run.refactor_commits()[0])


@requires_java
@requires_git
class RunIsolationTests(HarnessMixin, TempDirTestCase):
    """Cada experimento parte del mismo código y no se mezcla con los demás (#3, #4)."""

    @staticmethod
    def rewrite(call):
        return {"trimAll": TRIM_WITH_STREAMS, "countNonEmpty": REAL_EXTRACT}[call.method]

    LABELS = {"trimAll": [MAP], "countNonEmpty": [EXTRACT]}

    def bases(self, run, log=None):
        return {e["start_line"]: e["base_cc"] for e in run.entries(log)
                if e.get("event") == "decision" and "base_cc" in e}

    def branches(self, repo):
        return git(repo, "branch", "--list", "previa/*", "--format=%(refname:short)").split()

    def test_two_fresh_runs_with_different_penalties_share_the_base_code(self):
        run = self.harness(self.rewrite, self.LABELS).run(cyclo_penalty=0)
        first = self.bases(run)
        self.assertEqual(len(run.refactor_commits()), 2)

        run.run("--fresh", cyclo_penalty=5)
        self.assertEqual(self.bases(run), first)
        # con λ = 5 la extracción ya no compensa: solo queda el refactor de trimAll
        self.assertEqual(len(run.refactor_commits()), 1)
        self.assertEqual({e["cyclo_penalty"] for e in run.events("run_config")}, {5.0})

        # los refactors de la primera ejecución siguen en una rama
        previous, = self.branches(run.work_repo)
        subjects = git(run.work_repo, "log", "--format=%s", previous).splitlines()
        self.assertEqual(sum(s.startswith("refactor: ") for s in subjects), 2)

        run.run("--fresh", cyclo_penalty=5)
        self.assertIn(previous, self.branches(run.work_repo))

    def test_resuming_with_another_configuration_is_rejected(self):
        run = self.harness(self.rewrite, self.LABELS).run(cyclo_penalty=0)
        before = run.entries()
        with self.assertRaises(SystemExit) as error:
            run.run(cyclo_penalty=1)
        self.assertIn("λ: 0.0 en el log, 1.0 ahora", str(error.exception))
        self.assertEqual(run.entries(), before)
        self.assertEqual(run.llm.calls, [])

        run.run("--force-resume", cyclo_penalty=1)   # a petición expresa
        run.run(cyclo_penalty=1)                     # y desde ahí, la última configuración
        self.assertEqual(len(run.refactor_commits()), 2)

    def test_a_log_without_header_only_gives_a_warning(self):
        run = self.harness(self.rewrite, {"trimAll": [MAP]})
        line = next(iter(run.lines))
        run.log.write_text(json.dumps({"project": PROJECT, "file": REL_FILE, "start_line": line,
                                       "status": "keep_original"}) + "\n", encoding="utf-8")
        run.run()
        self.assertIn("no guarda con qué configuración", run.output.getvalue())
        self.assertEqual(run.llm.calls, [])

    def test_run_ids_have_their_own_log_and_copies(self):
        run = self.harness(self.rewrite, self.LABELS)
        for run_id, penalty in (("lambda_0", 0), ("lambda_5", 5)):
            run.run("--run-id", run_id, cyclo_penalty=penalty)
        logs = {i: run.root / f"refactor_log_{i}.jsonl" for i in ("lambda_0", "lambda_5")}
        self.assertEqual(self.bases(run, logs["lambda_0"]), self.bases(run, logs["lambda_5"]))
        commits = {i: sum(s.startswith("refactor: ") for s in commit_subjects(run.work / i / PROJECT))
                   for i in logs}
        self.assertEqual(commits, {"lambda_0": 2, "lambda_5": 1})
        self.assertFalse(run.log.exists())
        self.assertFalse(run.work_repo.exists())

    def test_fresh_on_one_project_keeps_the_results_of_the_others(self):
        run = self.harness(self.rewrite, {"trimAll": [MAP]}).run()
        with run.log.open("a", encoding="utf-8") as log:
            log.write(json.dumps({"event": "decision", "schema_version": 2, "project": "other",
                                  "file": "B.java", "start_line": 1, "status": "kept"}) + "\n")
        run.run("--fresh", "--project", PROJECT)
        self.assertEqual([e["project"] for e in run.events("decision")], ["other", PROJECT])
        # con otro λ quedarían mezcladas dos configuraciones en el mismo log
        with self.assertRaises(SystemExit):
            run.run("--fresh", "--project", PROJECT, cyclo_penalty=3)
        self.assertEqual(len(run.events("decision")), 2)

    def test_a_dry_run_does_not_block_a_later_real_run(self):
        run = self.harness(self.rewrite, self.LABELS).run("--dry-run")
        self.assertEqual(run.status("trimAll"), "kept_dry_run")
        self.assertTrue(all(e["dry_run"] for e in run.entries()))
        run.run(cyclo_penalty=2)   # ni bloquea la reanudación ni fija la configuración
        self.assertEqual(run.llm.methods_requested(), set(self.LABELS))
        self.assertEqual(run.status("trimAll"), ACCEPTED)

    def test_a_fresh_dry_run_does_not_delete_results(self):
        run = self.harness(self.rewrite, {"trimAll": [MAP]}).run()
        before = run.entries()
        run.run("--fresh", "--dry-run")
        self.assertEqual(run.entries()[:len(before)], before)
        self.assertEqual(len(run.refactor_commits()), 1)


@requires_java
@requires_git
class SourceOfTruthTests(HarnessMixin, TempDirTestCase):
    """El código que se mide, el que recibe el LLM y el que se refactoriza es el mismo (#2)."""

    def with_history(self, rewrite, labels):
        run = self.harness(rewrite, labels)
        init_repo(run.projects / PROJECT)
        return run

    def edit_project(self, run):
        """Cambio local en trimAll que no altera sus líneas ni las de los demás métodos."""
        edited = run.original.replace("result.add(value.trim());",
                                      "result.add(value.trim()); // cambio local")
        self.assertNotEqual(edited, run.original)
        run.project_file.write_text(edited, encoding="utf-8")

    def source_sent(self, run) -> str:
        return run.server.requests[-1]["json"]["messages"][-1]["content"]

    def test_uncommitted_changes_reach_the_copy_and_the_llm(self):
        for mode in ("stream", "batch"):
            with self.subTest(mode=mode):
                run = self.with_history(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]})
                self.edit_project(run)
                run.run("--dry-run", mode=mode)
                self.assertEqual(run.work_text(), run.project_file.read_text(encoding="utf-8"))
                self.assertIn("// cambio local", self.source_sent(run))
                self.assertNotIn("no es igual que en", run.output.getvalue())

    def test_a_copy_older_than_the_project_gives_a_warning(self):
        for mode in ("stream", "batch"):
            with self.subTest(mode=mode):
                run = self.with_history(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]})
                run.run("--dry-run", mode=mode)
                self.edit_project(run)
                run.run("--dry-run", mode=mode)
                self.assertIn("no es igual que en", run.output.getvalue())
                # se envía lo mismo que se va a medir y a sustituir: la versión de la copia
                self.assertNotIn("// cambio local", self.source_sent(run))

    def test_the_rest_of_the_file_does_not_change(self):
        """Ni los saltos de línea ni la codificación ni los saltos de página."""
        variants = {
            "CRLF": lambda text: text.replace("\n", "\r\n").encode("utf-8"),
            "ISO-8859-1": lambda text: text.encode("latin-1"),
            "salto de página": lambda text: text.replace("\n    public", "\n\f    public", 1)
                                                .encode("utf-8"),
        }
        for name, encode in variants.items():
            for mode in ("stream", "batch"):
                with self.subTest(variant=name, mode=mode):
                    run = self.with_history(lambda call: TRIM_WITH_STREAMS.replace("trim)", "trim /*→*/)"),
                                            {"trimAll": [MAP]})
                    text = run.original.replace("/** Proyecto", "/** Año. Proyecto")
                    run.project_file.write_bytes(encode(text))
                    git(run.projects / PROJECT, "config", "core.autocrlf", "false")
                    git(run.projects / PROJECT, "commit", "-qam", "variante")
                    with mock.patch.dict("os.environ", {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0":
                                                        "core.autocrlf", "GIT_CONFIG_VALUE_0": "false"}):
                        run.run(mode=mode)
                    self.assertEqual(run.status("trimAll"), ACCEPTED)
                    added, deleted, _file = git(run.work_repo, "show", "--numstat", "--format=",
                                                "HEAD").split()
                    self.assertLessEqual(int(added), TRIM_WITH_STREAMS.count("\n") + 1)
                    self.assertLessEqual(int(deleted), 7)   # las líneas de trimAll
                    result = (run.work_repo / REL_FILE).read_bytes()
                    self.assertIn("Año".encode("latin-1" if name == "ISO-8859-1" else "utf-8"), result)
                    self.assertEqual(result.count(b"\r\n"), result.count(b"\n") if name == "CRLF" else 0)
                    self.assertNotIn("\r", self.source_sent(run))

    def test_each_commit_only_touches_the_file_of_the_method(self):
        run = self.harness(lambda call: TRIM_WITH_STREAMS, {"trimAll": [MAP]})
        # un build que deja un fichero en la copia al pasar los tests del proyecto
        with mock.patch.object(rl.Loop, "_baseline_tests",
                               lambda self, project, path: (path / "report.txt").write_text("x") and None):
            run.run()
        self.assertEqual(run.status("trimAll"), ACCEPTED)
        self.assertEqual(git(run.work_repo, "show", "--name-only", "--format=", "HEAD").split(),
                         [REL_FILE])


class ScoringTests(unittest.TestCase):
    """Regla de selección con candidatos sintéticos (λ = 1)."""

    def select(self, *candidates, base_cyclo=5, rng=None):
        found = [{"technique": t, "cc": cc, "cyclo": cyclo} for t, cc, cyclo in candidates]
        best, value = scoring.select_best(found, 10, base_cyclo, 1.0, rng or random.Random(42))
        return best["technique"], value

    def test_highest_penalised_score_wins(self):
        self.assertEqual(self.select(("a", 2, 9), ("b", 4, 3), base_cyclo=3), ("b", 6))

    def test_ties_prefer_the_lower_cyclomatic_complexity(self):
        self.assertEqual(self.select(("a", 5, 4), ("b", 5, 2))[0], "b")

    def test_cyclomatic_decreases_are_not_rewarded(self):
        self.assertEqual(self.select(("a", 8, 1))[1], 2)

    def test_exact_ties_depend_only_on_the_seed_and_the_method(self):
        def winner(seed, line):
            rng = scoring.method_rng(seed, ("p", "A.java", line))
            return self.select(("a", 5, 4), ("b", 5, 4), rng=rng)[0]
        winners = [winner(42, line) for line in range(50)]
        self.assertEqual(set(winners), {"a", "b"})
        self.assertEqual(winners[::-1], [winner(42, line) for line in reversed(range(50))])
        self.assertNotEqual(winners, [winner(7, line) for line in range(50)])


if __name__ == "__main__":
    unittest.main()
