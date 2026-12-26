"""Validación funcional: qué refactor rompe la compilación o los tests, y cuáles se ejecutan."""

import csv
import re
import sys
import unittest
from unittest import mock

import validate_refactors as validate
from lib import build_tool, coverage, workspace
from tests.support import (TempDirTestCase, captured_output, commit_subjects, git, init_repo,
                           is_clean, requires_git, requires_java)

JAVA = "src/main/java/demo/A.java"

# «Compilador» y «tests» de mentira para no depender de Maven ni de la red. No compila si el
# código contiene NO_COMPILA; el test de cada método falla si su cuerpo contiene ROMPE.
BUILD = '''
import pathlib, re, sys
code = pathlib.Path("src/main/java/demo/A.java").read_text(encoding="utf-8")
if sys.argv[1] == "compile":
    if "NO_COMPILA" in code:
        sys.exit("src/main/java/demo/A.java:7: error: cannot find symbol")
else:
    out = pathlib.Path("target/surefire-reports"); out.mkdir(parents=True, exist_ok=True)
    cases = ['<testcase classname="demo.ATest" name="externo"><error/></testcase>']
    for name, body in re.findall(r"int (m\\\\d+)\\\\(\\\\) \\\\{(.*)\\\\}", code):
        cases.append(f'<testcase classname="demo.ATest" name="{name}">'
                     + ("<failure/>" if "ROMPE" in body else "") + "</testcase>")
    (out / "TEST-demo.ATest.xml").write_text("<testsuite>" + "".join(cases) + "</testsuite>")
'''.replace("\\\\", "\\")


class SplitCommandTests(unittest.TestCase):
    def test_quotes_group_words_on_every_system(self):
        command = '"C:/Program Files/mvn.cmd" -q "-Dname=a b" compile # no es un comentario'
        expected = ["C:/Program Files/mvn.cmd", "-q", "-Dname=a b", "compile", "#", "no", "es", "un", "comentario"]
        for windows in (True, False):
            with self.subTest(windows=windows):
                self.assertEqual(validate.split_command(command, windows), expected)

    def test_a_backslash_is_part_of_a_windows_path(self):
        self.assertEqual(validate.split_command(r'"C:\Program Files\mvn.cmd" C:\src', windows=True),
                         [r"C:\Program Files\mvn.cmd", r"C:\src"])
        self.assertEqual(validate.split_command(r"mi\ proyecto/mvnw compile", windows=False),
                         ["mi proyecto/mvnw", "compile"])


@requires_java
@requires_git
class ValidationTests(TempDirTestCase):
    METHODS = 9

    def setUp(self):
        super().setUp()
        self.copy = self.tmp / "out" / "demo"
        source = self.copy / JAVA
        source.parent.mkdir(parents=True)
        source.write_text("package demo;\nclass A {\n\n" + "\n\n\n\n\n\n".join(
            f"    int m{i}() {{ return {i}; }}" for i in range(self.METHODS)) + "\n}\n", encoding="utf-8")
        init_repo(self.copy)
        self.script = self.tmp / "build.py"
        self.script.write_text(BUILD, encoding="utf-8")

    def refactor(self, method, body, technique="extract_method"):
        path = self.copy / JAVA
        text = path.read_text(encoding="utf-8")
        path.write_text(re.sub(rf"int {method}\(\) \{{.*\}}", f"int {method}() {{ {body} }}", text),
                        encoding="utf-8")
        with captured_output():
            workspace.git_commit(self.copy, f"refactor: {technique} CC 0->0 {JAVA} {method}()", JAVA)

    def validate(self, *args):
        python = f'"{sys.executable}" "{self.script}"'.replace("\\", "/")
        argv = ["validate_refactors.py", "--project", "demo", "--compile-cmd", f"{python} compile",
                "--test-cmd", f"{python} test", *args]
        env = {"WORK_DIR": str(self.tmp / "out"), "DATA_DIR": str(self.tmp / "data")}
        with mock.patch.object(sys, "argv", argv), mock.patch.dict("os.environ", env), \
                mock.patch.object(coverage, "get_jars", side_effect=coverage.CoverageError("sin red")), \
                captured_output() as self.output:
            validate.main()
        with open(self.tmp / "data" / "validation_demo.csv", encoding="utf-8", newline="") as f:
            return {row["signature"].removesuffix("()"): row for row in csv.DictReader(f)}

    def test_finds_the_refactors_that_do_not_compile(self):
        for i in range(self.METHODS):
            self.refactor(f"m{i}", f"return NO_COMPILA{i};" if i in (2, 7) else f"return 0 + {i};")
        rows = self.validate()
        self.assertEqual({m for m, row in rows.items() if row["compiles"] == "no"}, {"m2", "m7"})
        self.assertEqual({row["compiles"] for m, row in rows.items() if m not in ("m2", "m7")}, {"sí"})
        self.assertIn("cannot find symbol", rows["m2"]["detail"])
        # menos compilaciones que refactors: se comprueban por grupos
        self.assertLessEqual(self.output.getvalue().count("compilación de"), 2 * self.METHODS)

    def test_finds_the_refactors_that_break_tests(self):
        for i, body in enumerate(["return 0 + 0;", "return 1; /* ROMPE */", "return NO_COMPILA;",
                                  "return 0 + 3;"]):
            self.refactor(f"m{i}", body)
        rows = self.validate("--tests")
        self.assertEqual({m: (r["compiles"], r["tests_pass"]) for m, r in rows.items()},
                         {"m0": ("sí", "sí"), "m1": ("sí", "no"), "m2": ("no", ""), "m3": ("sí", "sí")})
        self.assertIn("demo.ATest#m1", rows["m1"]["detail"])
        excluded = self.tmp / "data" / "validation_demo_tests_excluidos.txt"
        self.assertEqual(excluded.read_text(encoding="utf-8").split(), ["demo.ATest#externo"])
        self.assertIn("sin datos de cobertura", self.output.getvalue())

    def test_the_working_copy_is_not_modified(self):
        self.refactor("m0", "return 0 + 0;")
        before = commit_subjects(self.copy), git(self.copy, "rev-parse", "HEAD")
        self.validate("--tests")
        self.assertEqual((commit_subjects(self.copy), git(self.copy, "rev-parse", "HEAD")), before)
        self.assertTrue(is_clean(self.copy))

    def test_methods_added_by_a_refactor_are_measured(self):
        self.refactor("m1", "return extra(); } private int extra() { if (true) return 1; return 0;",
                      technique="lambda_map")
        row = self.validate()["m1"]
        self.assertEqual((row["new_methods"], row["cc_total"], row["cc_after"]), ("1", "1", "0"))

    def test_a_sample_is_reproducible(self):
        for i in range(self.METHODS):
            self.refactor(f"m{i}", f"return 0 + {i};")
        first = set(self.validate("--sample", "3"))
        self.assertEqual(len(first), 3)
        self.assertEqual(set(self.validate("--sample", "3")), first)

    def test_an_original_that_does_not_compile_is_an_error(self):
        path = self.copy / JAVA
        path.write_text(path.read_text(encoding="utf-8") + "// NO_COMPILA\n", encoding="utf-8")
        git(self.copy, "commit", "-qam", "roto de origen")
        self.refactor("m0", "return 0 + 0;")
        with self.assertRaisesRegex(SystemExit, "original de demo no compila"):
            self.validate()


class BuildToolTests(TempDirTestCase):
    def touch(self, *names):
        for name in names:
            path = self.tmp / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("<project><target name='build'/></project>", encoding="utf-8")

    def test_detects_the_tool_and_prefers_the_wrapper_of_the_project(self):
        self.assertIsNone(build_tool.detect(self.tmp))
        self.touch("build.xml")
        self.assertEqual(build_tool.detect(self.tmp).compile_command(), ["ant", "-q", "build"])
        self.touch("build.gradle")
        self.assertEqual(build_tool.detect(self.tmp).compile_command()[0], "gradle")
        self.touch("gradlew", "gradlew.bat")
        self.assertIn("gradlew", " ".join(build_tool.detect(self.tmp).compile_command()[:2]))

    def test_maven_only_builds_the_affected_modules(self):
        self.touch("pom.xml", "core/pom.xml", "web/api/pom.xml")
        tool = build_tool.detect(self.tmp)
        command = tool.compile_command(["web/api/src/main/java/A.java", "core/src/main/java/B.java"])
        self.assertEqual(command[command.index("-pl") + 1], "core,web/api")
        self.assertNotIn("-pl", tool.compile_command(["src/main/java/C.java"]))   # módulo raíz

    def test_finds_the_tests_of_any_module(self):
        self.touch("pom.xml", "core/src/main/java/A.java")
        self.assertFalse(build_tool.has_tests(self.tmp))
        self.touch("core/src/test/java/ATest.java")
        self.assertTrue(build_tool.has_tests(self.tmp))

    def test_a_command_that_cannot_run_or_does_not_end_is_a_failure(self):
        self.assertFalse(build_tool.run(["no-existe-este-comando"], self.tmp, 5).ok)
        slow = build_tool.run([sys.executable, "-c", "import time; time.sleep(30)"], self.tmp, 1)
        self.assertFalse(slow.ok)
        self.assertIn("no ha terminado", slow.output)


class CoverageTests(TempDirTestCase):
    def test_coverage_of_a_method_comes_from_its_lines(self):
        report = self.tmp / "jacoco.xml"
        report.write_text('<report name="x"><group name="g"><package name="demo"><sourcefile name="A.java">'
                          '<line nr="3" mi="0" ci="2"/><line nr="4" mi="3" ci="0"/><line nr="9" mi="1" ci="0"/>'
                          '</sourcefile></package></group></report>', encoding="utf-8")
        lines = coverage.parse_report(report)
        self.assertEqual(coverage.method_coverage(lines, JAVA, 2, 5), 50.0)
        self.assertEqual(coverage.method_coverage(lines, JAVA, 8, 10), 0.0)
        self.assertIsNone(coverage.method_coverage(lines, JAVA, 20, 30))
        self.assertIsNone(coverage.method_coverage(lines, "src/main/java/demo/BA.java", 2, 5))

    def test_a_download_with_the_wrong_content_is_rejected(self):
        with mock.patch.object(coverage.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b"<html>429</html>"
            with self.assertRaisesRegex(coverage.CoverageError, "SHA-256"):
                coverage.get_jars(self.tmp)
        self.assertEqual(list(self.tmp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
