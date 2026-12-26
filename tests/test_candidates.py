"""lib/candidates.py: qué cuenta como complejidad de un candidato, sin Java ni LLM."""

import unittest

from lib import ast_analyzer, candidates
from lib.java_source import JavaFile
from tests.support import TempDirTestCase, requires_java


def method(signature, cc=0, cyclo=1, enclosing="A", loc=3, invocations=0):
    return {"enclosing_class": enclosing, "method_signature": signature,
            "cognitive_complexity": cc, "cyclomatic_complexity": cyclo,
            "loc": loc, "method_invocations": invocations}


class MeasureTests(unittest.TestCase):
    TARGET = ("A", "m(int)")
    BEFORE = [method("m(int)", cc=20, cyclo=10), method("other()", cc=5)]

    def measure(self, *after, declared=0):
        return candidates.measure(self.BEFORE, list(after), self.TARGET, declared)

    def assertInvalid(self, reason, *after, declared=0):
        with self.assertRaisesRegex(candidates.InvalidCandidate, reason):
            self.measure(*after, declared=declared)

    def test_total_is_the_method_plus_every_new_method(self):
        result = self.measure(method("m(int)", cc=3, cyclo=4, loc=10, invocations=2),
                              method("other()", cc=5),
                              method("x()", cc=6, cyclo=3, loc=8, invocations=1),
                              method("y()", cc=1, cyclo=2, loc=4, enclosing="A.Helper"))
        self.assertEqual((result["cc"], result["main_cc"], result["extracted_cc"]), (10, 3, 7))
        self.assertEqual((result["cyclo"], result["main_cyclo"], result["extracted_cyclo"]), (9, 4, 5))
        self.assertEqual((result["loc"], result["invocations"]), (22, 3))
        self.assertEqual(result["new_method_count"], 2)

    def test_existing_methods_do_not_count(self):
        self.assertEqual(self.measure(method("m(int)", cc=3), method("other()", cc=5))["cc"], 3)

    def test_the_signature_must_be_preserved_and_unique(self):
        self.assertInvalid("firma", method("m(long)"), method("other()"))
        self.assertInvalid("más de una vez", method("m(int)"), method("m(int)"), method("other()"))

    def test_the_rest_of_the_file_must_be_intact(self):
        self.assertInvalid("elimina", method("m(int)"))
        self.assertInvalid("elimina", method("m(int)"), method("other()", enclosing="B"))
        self.assertInvalid("ya existen", method("m(int)"), method("other()"), method("other()"))
        self.assertInvalid("ya existen", method("m(int)"), method("other()"), method("x()"), method("x()"))

    def test_declared_helpers_must_all_be_measurable(self):
        self.assertInvalid("se declaran 2", method("m(int)"), method("other()"), method("x()"), declared=2)

    def test_an_overload_or_another_class_is_a_different_method(self):
        result = self.measure(method("m(int)", cc=1), method("other()"), method("other(int)", cc=2),
                              method("m(int)", cc=4, enclosing="A.B"))
        self.assertEqual(result["cc"], 7)


@requires_java
class InsertTests(TempDirTestCase):
    def test_measures_the_candidate_and_leaves_the_file_alone(self):
        java = self.tmp / "A.java"
        java.write_text("class A {\n    int m() {\n        return 1;\n    }\n}\n", encoding="utf-8")
        file = JavaFile.read(java)
        helper = "int other() { if (x) { return 1; } return 2; }"
        changed, result = candidates.insert(file, ("A", "m()"), "int m() { return other(); }", [helper])
        self.assertEqual((result["cc"], result["new_method_count"]), (1, 1))
        self.assertEqual(changed.text, f"class A {{\n    int m() {{ return other(); }}\n\n    {helper}\n}}\n")
        for main in ("int m() { return 1", "int n() { return 100000; }"):
            with self.assertRaises(candidates.InvalidCandidate):
                candidates.insert(file, ("A", "m()"), main, [])
        self.assertEqual(JavaFile.read(java), file)

    def test_what_is_measured_is_what_is_written(self):
        """Un fichero ISO-8859-1 no puede guardar todos los caracteres: se escapan."""
        java = self.tmp / "A.java"
        java.write_bytes('class A {\r\n    String m() { return "año"; }\r\n}\r\n'.encode("latin-1"))
        changed, _result = candidates.insert(JavaFile.read(java), ("A", "m()"),
                                             'String m() { return "año €😀"; }', [])
        changed.write(java)
        self.assertEqual(JavaFile.read(java), changed)
        self.assertIn('return "año \\u20ac\\ud83d\\ude00"; }\r\n'.encode("latin-1"), java.read_bytes())
        self.assertEqual(len(ast_analyzer.analyze_all_methods(str(java))), 1)


if __name__ == "__main__":
    unittest.main()
