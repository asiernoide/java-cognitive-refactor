"""Contrato del analizador Java (ast-analyzer.jar) a través de su CLI.

Los valores esperados salen de la especificación de Cognitive Complexity de SonarSource
y de las definiciones de docs/ast-metrics.md, no de lo que devuelva hoy el analizador.
"""

import functools
import json
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from lib import ast_analyzer as ast
from tests.support import (FIXTURES, JAR, TempDirTestCase, analyze, captured_output, known_bug,
                           requires_java, run_jar, scan, scan_report)

METRICS_PROJECT = FIXTURES / "metrics_project"
COGNITIVE_JAVA = METRICS_PROJECT / "src" / "main" / "java" / "metrics" / "CognitiveCases.java"
MODERN_JAVA = FIXTURES / "modern_syntax" / "ModernSyntax.java"
SCAN_PROJECT = FIXTURES / "scan_project"

COGNITIVE_COMPLEXITY = {
    "plain": 0, "ifOnly": 1, "ifElse": 2, "elseIfElse": 3, "nestedIfs": 6,
    "elseNesting": 4, "loops": 6, "sumOfPrimes": 7, "getWords": 1, "switchNested": 3,
    "logicalSequences": 4, "mixedOperators": 3, "negatedGroup": 3, "ternaryNested": 3,
    "multiCatch": 2, "tryCatchNesting": 9, "labeledBreak": 7, "plainBreak": 3,
    "lambdaNesting": 2, "lambdaInLoop": 4, "anonymousClass": 2, "localClass": 2,
}

# McCabe: 1 + if/bucles/case con etiqueta/catch/ternario + cada && y ||.
CYCLOMATIC_COMPLEXITY = {
    "plain": 1, "ifOnly": 2, "ifElse": 2, "elseIfElse": 3, "nestedIfs": 4, "loops": 4,
    "getWords": 4, "logicalSequences": 7, "mixedOperators": 4, "ternaryNested": 3,
    "multiCatch": 3, "tryCatchNesting": 6,
}

LINE_FIELDS = {"method_start_line", "method_end_line"}


@functools.lru_cache(maxsize=None)
def scan_fixture(project, threshold=-1):
    """Escaneo cacheado de un fixture de solo lectura (cada JVM cuesta ~0,5 s)."""
    return tuple(scan(project, threshold))


def scan_modern():
    """Todos los métodos de ModernSyntax.java, copiado a un proyecto temporal con src/main/java."""
    with tempfile.TemporaryDirectory(prefix="tfm_modern_") as tmp:
        sources = Path(tmp) / "src" / "main" / "java" / "modern"
        sources.mkdir(parents=True)
        shutil.copy(MODERN_JAVA, sources)
        return scan(Path(tmp))


def methods_of(project, enclosing_class, cached=True):
    found = scan_fixture(project) if cached else scan(project)
    return {m["method_name"]: m for m in found if m["enclosing_class"] == enclosing_class}


@requires_java
class ComplexityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.methods = methods_of(METRICS_PROJECT, "CognitiveCases")

    def test_cognitive_complexity_follows_the_specification(self):
        for name, expected in COGNITIVE_COMPLEXITY.items():
            with self.subTest(method=name):
                self.assertEqual(self.methods[name]["cognitive_complexity"], expected)

    def test_cyclomatic_complexity_counts_every_decision_point(self):
        for name, expected in CYCLOMATIC_COMPLEXITY.items():
            with self.subTest(method=name):
                self.assertEqual(self.methods[name]["cyclomatic_complexity"], expected)

    def test_loc_is_the_declared_range(self):
        for name, m in self.methods.items():
            with self.subTest(method=name):
                self.assertEqual(m["loc"], m["method_end_line"] - m["method_start_line"] + 1)


@requires_java
class StructuralMetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = methods_of(METRICS_PROJECT, "StructuralCases")

    def assertMetrics(self, method, **expected):
        actual = {key: self.m[method][key] for key in expected}
        self.assertEqual(actual, expected, method)

    def test_collapsible_if_chains(self):
        self.assertMetrics("collapsible", nested_if_chains=1, nested_if_chains_with_else=0)
        self.assertMetrics("innerElse", nested_if_chains=0, nested_if_chains_with_else=1)
        self.assertMetrics("codeBetween", nested_if_chains=0, nested_if_chains_with_else=0)

    def test_if_nesting_depth(self):
        self.assertMetrics("collapsible", max_if_nesting=2)
        self.assertMetrics("codeBetween", max_if_nesting=2)
        self.assertMetrics("elseIfIsFlat", max_if_nesting=1)

    def test_stream_candidate_loops(self):
        self.assertMetrics("mapLoop", map_candidate_loops=1, filter_map_candidate_loops=0,
                           reduce_candidate_loops=0, simple_foreach_count=1)
        self.assertMetrics("filterMapLoop", map_candidate_loops=0, filter_map_candidate_loops=1,
                           reduce_candidate_loops=0, simple_foreach_count=0)

    def test_counters(self):
        self.assertMetrics("counters", return_count=5, try_catch_count=1, switch_case_count=2,
                           branch_count=5, parameter_count=3)
        self.assertMetrics("loopBodies", foreach_count=2, simple_foreach_count=2,
                           loop_body_max_statements=3)

    def test_ifs_inside_case_and_catch_are_counted(self):
        self.assertMetrics("ifsInsideSwitchAndCatch", max_if_nesting=2, nested_if_chains=2)

    def test_ifs_inside_nested_blocks_are_counted(self):
        self.assertMetrics("ifsInsideLambda", max_if_nesting=2, nested_if_chains=1)
        self.assertMetrics("ifsInsideAnonymousClass", max_if_nesting=2, nested_if_chains=1)
        self.assertMetrics("ifsInsideSynchronizedAndLabel", max_if_nesting=2, nested_if_chains=1)
        # la profundidad se arrastra a través del case: if > switch > if > if
        self.assertMetrics("ifAroundSwitch", max_if_nesting=3, nested_if_chains=1)

    def test_outer_else_prevents_collapsing(self):
        self.assertMetrics("outerElse", nested_if_chains=0, nested_if_chains_with_else=0)
        self.assertMetrics("bothElse", nested_if_chains=0, nested_if_chains_with_else=1)

    def test_else_if_without_else_is_still_collapsible(self):
        # else if (b) { if (c) … } equivale a else if (b && c) …
        self.assertMetrics("chainInElseIf", nested_if_chains=1, max_if_nesting=2)

    def assertLoopPattern(self, method, pattern):
        """El único foreach del método cuenta en `pattern` y en ninguna otra métrica."""
        expected = dict.fromkeys(("map", "filter_map", "reduce"), 0)
        if pattern is not None:
            expected[pattern] = 1
        self.assertMetrics(method, **{f"{p}_candidate_loops": n for p, n in expected.items()})

    def test_reduce_requires_an_accumulation(self):
        for method in ("reduceWithGuard", "sumAndCount", "onlySum", "derivedValueWithGuard",
                       "maxWithGuard", "maxWithCall", "accumulatesInField"):
            with self.subTest(method=method):
                self.assertLoopPattern(method, "reduce")
        for method in ("notAccumulating", "indexIsNotTheResult", "accumulatesInsideTheLoop",
                       "accumulationWithElse"):
            with self.subTest(method=method):
                self.assertLoopPattern(method, None)

    def test_map_and_filter_require_simple_bodies(self):
        for method in ("mapLoop", "straySemicolonsDoNotCount"):
            with self.subTest(method=method):
                self.assertLoopPattern(method, "map")
        for method in ("nestedLoopIsNotMap", "blockInsideFilterIsNotSimple", "returnIsNotMap",
                       "tryIsNotMap", "breakIsNotFilterMap", "emptyBodyIsNotMap"):
            with self.subTest(method=method):
                if method == "nestedLoopIsNotMap":   # tiene dos foreach: ninguno es candidato
                    self.assertMetrics(method, foreach_count=2)
                self.assertLoopPattern(method, None)


@requires_java
class ModernSyntaxTests(unittest.TestCase):
    """Sintaxis de Java 12-17: records, switch con flechas, patrones y text blocks."""

    # Valores contrastados con CognitiveComplexityVisitor de sonar-java 7.30.
    COGNITIVE = {"clampedX": 1, "arrowStatement": 1, "patternMatching": 2, "textBlock": 1,
                 "localRecord": 2}
    # Etiquetas `case` de cada método: sentencia o expresión, y `case 1, 2` cuenta una vez.
    CASES = {"switchExpression": 2, "groupedCases": 2, "arrowStatement": 1}

    @classmethod
    def setUpClass(cls):
        cls.methods = {m["method_name"]: m for m in scan_modern()}

    def test_accepts_java_17_syntax(self):
        for name, expected in self.COGNITIVE.items():
            with self.subTest(method=name):
                self.assertEqual(self.methods[name]["cognitive_complexity"], expected)

    def test_contextual_keywords_are_still_valid_identifiers(self):
        cases = {
            "sealed.java": "class A { boolean sealed() { int sealed = 1; return sealed > 0; } }",
            "permits.java": "class A { int m(int permits) { return permits; } }",
            "record.java": "class record { int m() { return 1; } }",
            # con sintaxis moderna en el mismo fichero
            "mixed.java": "class A { int m(int sealed) { return switch (sealed) "
                          "{ case 1 -> 1; default -> 0; }; } }",
        }
        with tempfile.TemporaryDirectory(prefix="tfm_keywords_") as tmp:
            for name, source in cases.items():
                with self.subTest(file=name):
                    java = Path(tmp) / name
                    java.write_text(source, encoding="utf-8")
                    self.assertEqual(run_jar(java, 1).returncode, 0)

    def test_case_labels_count_the_same_in_every_metric(self):
        for name, cases in self.CASES.items():
            with self.subTest(method=name):
                m = self.methods[name]
                self.assertEqual((m["switch_case_count"], m["branch_count"],
                                  m["cyclomatic_complexity"]), (cases, cases, 1 + cases))

    def test_methods_of_local_records_belong_to_the_enclosing_method(self):
        self.assertIn("localRecord", self.methods)
        self.assertNotIn("max", self.methods)

    @known_bug(6)
    def test_switch_expression_counts_like_a_switch(self):
        # sonar-java (S3776) NO suma por una switch expression; ver la discusión en la issue.
        self.assertEqual(self.methods["switchExpression"]["cognitive_complexity"], 1)


@requires_java
class LookupTests(TempDirTestCase):
    """Las distintas formas de pedir un método devuelven las mismas métricas."""

    def test_line_signature_and_scan_agree(self):
        scanned = methods_of(METRICS_PROJECT, "CognitiveCases")
        expected = {k: v for k, v in scanned["sumOfPrimes"].items() if k != "file"}
        for anchor in (expected["method_start_line"] + 2,     # una línea dentro del cuerpo
                       "sumOfPrimes(int)",
                       "CognitiveCases.sumOfPrimes(int)"):
            with self.subTest(anchor=anchor):
                self.assertEqual(analyze(COGNITIVE_JAVA, anchor), expected)

    def test_comments_and_blank_lines_do_not_change_metrics(self):
        project = self.tmp / "shifted"
        target = project / "src" / "main" / "java" / "metrics" / "CognitiveCases.java"
        target.parent.mkdir(parents=True)
        lines = COGNITIVE_JAVA.read_text(encoding="utf-8").splitlines(keepends=True)
        target.write_text(lines[0] + "\n// comentario\n\n" + "".join(lines[1:]), encoding="utf-8")

        original = methods_of(METRICS_PROJECT, "CognitiveCases")
        shifted = methods_of(project, "CognitiveCases", cached=False)
        self.assertEqual(original.keys(), shifted.keys())
        for name in original:
            with self.subTest(method=name):
                strip = lambda m: {k: v for k, v in m.items() if k not in LINE_FIELDS}
                self.assertEqual(strip(shifted[name]), strip(original[name]))
                self.assertEqual(shifted[name]["method_start_line"],
                                 original[name]["method_start_line"] + 3)

    def test_nested_class_is_part_of_the_identity(self):
        java = self.tmp / "Outer.java"
        java.write_text("class Outer {\n  int m() { return 1; }\n"
                        "  class Inner {\n    int m() { if (true) { return 2; } return 3; }\n  }\n}\n",
                        encoding="utf-8")
        inner = analyze(java, "Outer.Inner.m()")
        self.assertEqual(inner["enclosing_class"], "Outer.Inner")
        self.assertEqual(inner["cognitive_complexity"], 1)
        self.assertEqual(analyze(java, "Outer.m()")["cognitive_complexity"], 0)

    def test_all_lists_the_methods_of_one_file(self):
        java = self.tmp / "All.java"
        java.write_text("class All {\n  All() { }\n  int a() { return 1; }\n  int a(int x) { return x; }\n"
                        "  abstract static class Inner {\n    abstract void noBody();\n"
                        "    public boolean equals(Object o) { return new Object() {\n"
                        "      boolean same() { return true; } }.same(); }\n  }\n}\n",
                        encoding="utf-8")
        methods = analyze(java, "--all")
        self.assertEqual({(m["enclosing_class"], m["method_signature"]) for m in methods},
                         {("All", "All()"), ("All", "a()"), ("All", "a(int)"),
                          ("All.Inner", "equals(Object)")})
        self.assertEqual([m for m in methods if m["method_signature"] == "a(int)"],
                         [analyze(java, "All.a(int)")])

    def test_class_prefix_matches_the_whole_class_name(self):
        java = self.tmp / "Pair.java"
        java.write_text("class Pair {\n  class MyInner { int m() { return 1; } }\n"
                        "  class Inner { int m() { if (true) { return 2; } return 3; } }\n}\n",
                        encoding="utf-8")
        for anchor, found in {"Inner.m()": "Pair.Inner", "Pair.Inner.m()": "Pair.Inner",
                              "MyInner.m()": "Pair.MyInner"}.items():
            with self.subTest(anchor=anchor):
                self.assertEqual(analyze(java, anchor)["enclosing_class"], found)
        self.assertEqual(run_jar(java, "ner.m()").returncode, 2)

    def test_varargs_are_part_of_the_signature(self):
        java = self.tmp / "Args.java"
        java.write_text("class Args {\n  int m(String a) { return 1; }\n"
                        "  int m(String... a) { if (true) { return 2; } return 3; }\n}\n",
                        encoding="utf-8")
        for anchor, complexity in {"m(String)": 0, "m(String...)": 1, "m(String ...)": 1}.items():
            with self.subTest(anchor=anchor):
                self.assertEqual(analyze(java, anchor)["cognitive_complexity"], complexity)
        self.assertEqual(analyze(java, 3)["method_signature"], "m(String...)")

    def test_exit_codes(self):
        bad = self.tmp / "Bad.java"
        bad.write_text("class { esto no es java", encoding="utf-8")
        cases = {
            "sin argumentos": ((), 1),
            "línea sin método": ((COGNITIVE_JAVA, 999999), 2),
            "firma inexistente": ((COGNITIVE_JAVA, "noExiste(int)"), 2),
            "fichero no parseable": ((bad, 1), 3),
        }
        for label, (args, code) in cases.items():
            with self.subTest(case=label):
                self.assertEqual(run_jar(*args).returncode, code)



@requires_java
class ScanTests(TempDirTestCase):
    """Modo scan: qué métodos y qué ficheros entran en el dataset."""

    def write_java(self, path, method_body="return 1;"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"public class {path.stem} {{\n  public int m() {{ {method_body} }}\n}}\n",
                        encoding="utf-8")

    def test_only_methods_above_the_threshold(self):
        everything = scan_fixture(SCAN_PROJECT)
        above_one = scan_fixture(SCAN_PROJECT, 1)
        self.assertEqual([m for m in everything if m["cognitive_complexity"] > 1], list(above_one))
        self.assertEqual([m["method_name"] for m in scan_fixture(SCAN_PROJECT, 15)], ["veryComplex"])
        self.assertEqual(scan_fixture(SCAN_PROJECT, 1000), ())

    def test_reports_paths_relative_to_the_project_with_forward_slashes(self):
        found = scan_fixture(SCAN_PROJECT, 15)
        self.assertEqual(found[0]["file"], "src/main/java/com/example/Complex.java")

    def test_excludes_what_sonarqube_s3776_excludes(self):
        names = {m["method_name"] for m in scan_fixture(SCAN_PROJECT)}
        self.assertIn("simpleIf", names)
        self.assertNotIn("equals", names)
        self.assertNotIn("hashCode", names)
        self.assertNotIn("run", names)  # método de una clase anónima

    def test_excludes_methods_of_local_classes(self):
        names = {m["method_name"] for m in scan_fixture(METRICS_PROJECT)}
        self.assertIn("localClass", names)
        self.assertNotIn("check", names)

    def test_multi_module_sources_without_build_output(self):
        module = self.tmp / "multi" / "moduleA"
        (module / "pom.xml").parent.mkdir(parents=True)
        (module / "pom.xml").write_text("<project/>", encoding="utf-8")
        self.write_java(module / "src" / "main" / "java" / "A.java")
        self.write_java(module / "target" / "classes" / "Copy.java")
        files = [m["file"] for m in scan(self.tmp / "multi")]
        self.assertEqual(files, ["moduleA/src/main/java/A.java"])

    def test_ant_layout_excludes_tests(self):
        project = self.tmp / "ant"
        project.mkdir()
        (project / "build.xml").write_text("<project/>", encoding="utf-8")
        self.write_java(project / "src" / "com" / "example" / "Main.java")
        self.write_java(project / "src" / "test" / "com" / "example" / "MainTest.java")
        files = [m["file"] for m in scan(project)]
        self.assertEqual(files, ["src/com/example/Main.java"])

    def test_keeps_production_packages_named_test(self):
        project = self.tmp / "maven"
        project.mkdir()
        (project / "pom.xml").write_text("<project/>", encoding="utf-8")
        self.write_java(project / "src" / "main" / "java" / "test" / "Edge.java")
        self.assertEqual([m["file"] for m in scan(project)], ["src/main/java/test/Edge.java"])

    def test_one_unparseable_file_does_not_hide_the_rest(self):
        project = self.tmp / "mixed"
        self.write_java(project / "src" / "main" / "java" / "Good.java")
        broken = project / "src" / "main" / "java" / "Broken.java"
        broken.write_text("class Broken { void m( {", encoding="utf-8")
        huge = project / "src" / "main" / "java" / "Huge.java"   # desborda la pila del parser
        huge.write_text("class Huge { int m() { return 0" + " + 1" * 60_000 + "; } }", encoding="utf-8")
        report = scan_report(project)
        self.assertEqual([m["file"] for m in report["methods"]], ["src/main/java/Good.java"])
        self.assertEqual(report["files"], 3)
        self.assertEqual({e["file"] for e in report["errors"]},
                         {"src/main/java/Broken.java", "src/main/java/Huge.java"})
        self.assertTrue(all(e["message"] for e in report["errors"]))

    def test_missing_directory_fails(self):
        result = run_jar("scan", self.tmp / "nope")
        self.assertEqual(result.returncode, 1)


class PythonWrapperTests(TempDirTestCase):
    """lib/ast_analyzer.py: los fallos del analizador se convierten en «sin resultado» o en
    un AnalyzerError con el motivo."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(ast, "JAVA_ANALYZER_JAR", str(JAR))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_source_file_does_not_run_java(self):
        with mock.patch.object(ast.subprocess, "Popen") as popen, captured_output():
            self.assertIsNone(ast.analyze_method(str(self.tmp / "nope.java"), 1))
        popen.assert_not_called()

    def test_missing_java_is_reported_as_no_result(self):
        java = self.tmp / "A.java"
        java.write_text("class A { void m() {} }", encoding="utf-8")
        with mock.patch.object(ast, "_server", ast._Server()), captured_output() as output, \
                mock.patch.dict("os.environ", {"PATH": str(self.tmp)}):
            self.assertIsNone(ast.analyze_method_by_signature(str(java), "m()"))
        self.assertIn("PATH", output.getvalue())

    @requires_java
    def test_unparseable_code_gives_no_result_and_a_reason(self):
        bad = self.tmp / "Bad.java"
        bad.write_text("class Bad { void m( {", encoding="utf-8")
        with captured_output() as output:
            self.assertIsNone(ast.analyze_method(str(bad), 1))
        self.assertIn("Parse error", output.getvalue())
        with self.assertRaisesRegex(ast.AnalyzerError, "Parse error"):
            ast.analyze_all_methods(str(bad))

    @requires_java
    def test_all_methods_follow_the_content_of_the_file(self):
        java = self.tmp / "A.java"
        java.write_text("class A { void m() {} }", encoding="utf-8")
        names = lambda: [m["method_name"] for m in ast.analyze_all_methods(str(java))]
        self.assertEqual(names(), ["m"])
        java.write_text("class A { void m() {} void n() {} }", encoding="utf-8")
        self.assertEqual(names(), ["m", "n"])
        java.write_text("class A { void m( }", encoding="utf-8")
        with self.assertRaises(ast.AnalyzerError):
            ast.analyze_all_methods(str(java))

    @requires_java
    def test_scan_returns_one_row_per_complex_method(self):
        result = ast.scan_project_complex_methods(str(SCAN_PROJECT), threshold=15)
        self.assertEqual(list(result.methods["method_name"]), ["veryComplex"])
        self.assertIn("file", result.methods.columns)
        self.assertGreater(result.files, 0)
        self.assertEqual(result.errors, [])

    def test_missing_requirements_have_a_clear_message(self):
        scan_empty = lambda: ast.scan_project_complex_methods(str(self.tmp))
        with mock.patch.dict("os.environ", {"PATH": str(self.tmp)}):
            for call in (ast.check_requirements, scan_empty):
                with self.assertRaisesRegex(ast.AnalyzerError, "java.*PATH"):
                    call()

    @requires_java
    def test_missing_jar_has_a_clear_message(self):
        with mock.patch.object(ast, "JAVA_ANALYZER_JAR", str(self.tmp / "nope.jar")):
            for call in (ast.check_requirements, lambda: ast.scan_project_complex_methods(str(self.tmp))):
                with self.assertRaisesRegex(ast.AnalyzerError, "nope.jar.*compílalo"):
                    call()

    def test_an_analyzer_that_hangs_is_an_error(self):
        with mock.patch.object(ast.subprocess, "run",
                               side_effect=ast.subprocess.TimeoutExpired("java", 1)):
            with self.assertRaisesRegex(ast.AnalyzerError, "no ha terminado"):
                ast.scan_project_complex_methods(str(self.tmp))

    def test_a_jar_without_error_report_must_be_rebuilt(self):
        old = ast.subprocess.CompletedProcess([], 0, stdout="[]", stderr="")
        with mock.patch.object(ast.subprocess, "run", return_value=old):
            with self.assertRaisesRegex(ast.AnalyzerError, "vuelve a compilarlo"):
                ast.scan_project_complex_methods(str(self.tmp))


class ServerTests(TempDirTestCase):
    """Modo serve: mismas métricas que una ejecución por medición, con un solo proceso."""

    def setUp(self):
        super().setUp()
        self.server = ast._Server()
        self.addCleanup(self.server.stop)
        patcher = mock.patch.object(ast, "JAVA_ANALYZER_JAR", str(JAR))
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_process(self, code):
        """Sustituye al analizador por un script de Python."""
        popen = ast.subprocess.Popen
        self.started = []

        def start(command, **options):
            self.started.append(command)
            return popen([sys.executable, "-c", code], **options)
        for patcher in (mock.patch.object(ast.subprocess, "Popen", start),
                        mock.patch.object(ast, "check_requirements")):
            patcher.start()
            self.addCleanup(patcher.stop)

    @requires_java
    def test_same_answers_as_one_run_per_measure(self):
        for java in sorted(FIXTURES.rglob("*.java")):
            every = self.server.ask({"file": str(java), "anchor": "--all"})
            self.assertEqual(every, json.loads(run_jar(java, "--all").stdout), java.name)
            source = java.read_bytes().decode("utf-8")
            self.assertEqual(self.server.ask({"source": source, "anchor": "--all"}), every, java.name)
            for m in every[:1]:
                signature = f"{m['enclosing_class']}.{m['method_signature']}"
                self.assertEqual(self.server.ask({"file": str(java), "anchor": signature}), m)
                self.assertEqual(self.server.ask({"file": str(java), "anchor": str(m["method_start_line"])}), m)

    @requires_java
    def test_errors_do_not_stop_the_server(self):
        good = {"source": 'class Año { String m() { return "ñ€😀"; } }', "anchor": "Año.m()"}
        self.assertEqual(self.server.ask(good)["enclosing_class"], "Año")
        process = self.server._process
        deep = "class A { int m() { return " + "(" * 20000 + "1" + ")" * 20000 + "; } }"
        for request, message in (({"source": "class A { void m( {", "anchor": "1"}, "Parse error"),
                                 ({"source": "class A { }", "anchor": "m()"}, "No se encontró"),
                                 ({"source": "class A { }", "anchor": "m("}, "Firma inválida"),
                                 ({"source": deep, "anchor": "--all"}, "StackOverflow")):
            with self.subTest(message=message), self.assertRaisesRegex(ast.AnalyzerError, message):
                self.server.ask(request)
        self.assertEqual(self.server.ask(good)["enclosing_class"], "Año")
        self.assertIs(self.server._process, process)

    @requires_java
    def test_a_dead_process_is_replaced(self):
        request = {"source": "class A { void m() { } }", "anchor": "--all"}
        first = self.server.ask(request)
        self.server._process.kill()
        self.assertEqual(self.server.ask(request), first)

    @requires_java
    def test_threads_get_their_own_answer(self):
        def names(i):
            return [m["method_name"] for m in self.server.ask(
                {"source": f"class A {{ void m{i}() {{ }} }}", "anchor": "--all"})]
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(names, range(40))), [[f"m{i}"] for i in range(40)])

    def test_a_process_that_hangs_is_stopped(self):
        self.fake_process("import time; time.sleep(60)")
        with self.assertRaisesRegex(ast.AnalyzerError, "no ha terminado en 0.2 s"):
            self.server.ask({}, timeout=0.2)
        self.assertIsNone(self.server._process)

    def test_a_jar_without_server_mode_must_be_rebuilt(self):
        self.fake_process("import sys; sys.exit('Uso: java -jar ...')")
        with self.assertRaisesRegex(ast.AnalyzerError, "Uso: java.*vuelve a compilarlo"):
            self.server.ask({})
        self.assertEqual(len(self.started), 2)


if __name__ == "__main__":
    unittest.main()
