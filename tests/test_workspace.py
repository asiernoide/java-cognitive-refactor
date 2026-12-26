"""Copias de trabajo (out/): el refactor se hace sobre una copia con git y el proyecto
original no se toca nunca."""

import unittest
from unittest import mock

from lib import workspace
from tests.support import (TempDirTestCase, captured_output, commit_subjects, git, init_repo,
                           is_clean, requires_git)

SOURCE = "src/A.java"


@requires_git
class WorkspaceTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "projects"
        self.work = self.tmp / "work"
        for name in ("alpha", "beta"):
            source = self.projects / name / SOURCE
            source.parent.mkdir(parents=True)
            source.write_text(f"class A {{ /* {name} */ }}\n", encoding="utf-8")

    def ensure(self, only=None, fresh=False):
        with captured_output():
            return dict(workspace.ensure_workspace(str(self.projects), str(self.work), only=only,
                                                   fresh=fresh))

    def test_creates_a_clean_git_copy_of_each_project(self):
        copies = self.ensure()
        self.assertEqual(set(copies), {"alpha", "beta"})
        for name, path in copies.items():
            with self.subTest(project=name):
                self.assertEqual((path / SOURCE).read_text(encoding="utf-8"),
                                 (self.projects / name / SOURCE).read_text(encoding="utf-8"))
                self.assertTrue(is_clean(path))
                self.assertEqual(len(commit_subjects(path)), 1)
                self.assertFalse((self.projects / name / ".git").exists())

    def test_keeps_the_history_of_projects_under_git(self):
        init_repo(self.projects / "alpha")
        copy = self.ensure(only=["alpha"])["alpha"]
        self.assertEqual(git(copy, "rev-parse", "HEAD"), git(self.projects / "alpha", "rev-parse", "HEAD"))

    def test_existing_copies_are_reused_with_their_commits(self):
        copy = self.ensure()["alpha"]
        (copy / SOURCE).write_text("class A { int refactored; }\n", encoding="utf-8")
        with captured_output():
            workspace.git_commit(copy, "refactor: prueba", SOURCE)
        self.assertEqual(self.ensure()["alpha"], copy)
        self.assertEqual(commit_subjects(copy)[0], "refactor: prueba")

    def test_two_fresh_copies_in_the_same_second_keep_both_results(self):
        with mock.patch("time.strftime", return_value="20260101-000000"), captured_output():
            copy = self.ensure(only=["alpha"])["alpha"]
            for i in range(3):
                (copy / SOURCE).write_text(f"class A {{ int refactored{i}; }}\n", encoding="utf-8")
                workspace.git_commit(copy, "refactor: x", SOURCE)
                copy = self.ensure(only=["alpha"], fresh=True)["alpha"]
        branches = git(copy, "branch", "--list", "previa/*", "--format=%(refname:short)").split()
        saved = {git(copy, "show", f"{b}:{SOURCE}").split()[-2] for b in branches}
        self.assertEqual(saved, {"refactored0;", "refactored1;", "refactored2;"})

    def test_a_fresh_copy_starts_from_the_project_and_keeps_old_refactors_in_a_branch(self):
        for name in ("alpha", "beta"):   # con y sin historial git en el proyecto
            with self.subTest(project=name):
                if name == "alpha":
                    init_repo(self.projects / name)
                copy = self.ensure(only=[name])[name]
                (copy / SOURCE).write_text("class A { int refactored; }\n", encoding="utf-8")
                with captured_output():
                    workspace.git_commit(copy, "refactor: prueba", SOURCE)
                (copy / "basura.txt").write_text("resto de otra ejecución", encoding="utf-8")

                with captured_output():
                    pairs = workspace.ensure_workspace(str(self.projects), str(self.work),
                                                       only=[name], fresh=True)
                self.assertEqual(pairs, [(name, copy)])
                self.assertEqual((copy / SOURCE).read_text(encoding="utf-8"),
                                 (self.projects / name / SOURCE).read_text(encoding="utf-8"))
                self.assertFalse((copy / "basura.txt").exists())
                self.assertTrue(is_clean(copy))
                self.assertEqual(len(commit_subjects(copy)), 1)
                branch = git(copy, "branch", "--list", "previa/*", "--format=%(refname:short)").strip()
                self.assertEqual(git(copy, "log", "-1", "--format=%s", branch).strip(),
                                 "refactor: prueba")
        self.assertEqual({p.name for p in self.work.iterdir()}, {"alpha", "beta"})

    def test_only_selected_projects(self):
        self.assertEqual(set(self.ensure(only=["beta"])), {"beta"})
        self.assertFalse((self.work / "alpha").exists())

    def test_missing_projects_directory_is_an_error(self):
        with self.assertRaises(FileNotFoundError), captured_output():
            workspace.ensure_workspace(str(self.tmp / "nope"), str(self.work))

    def test_restore_discards_uncommitted_changes(self):
        copy = self.ensure()["alpha"]
        original = (copy / SOURCE).read_text(encoding="utf-8")
        for path in (SOURCE, SOURCE.replace("/", "\\")):
            with self.subTest(path=path):
                (copy / SOURCE).write_text("roto", encoding="utf-8")
                workspace.git_restore(copy, path)
                self.assertEqual((copy / SOURCE).read_text(encoding="utf-8"), original)

    def test_commit_does_not_depend_on_the_global_git_identity(self):
        copy = self.ensure()["alpha"]
        (copy / SOURCE).write_text("class A { int x; }\n", encoding="utf-8")
        with captured_output():
            workspace.git_commit(copy, "refactor: identidad", SOURCE)
        self.assertTrue(is_clean(copy))
        self.assertEqual(git(copy, "log", "-1", "--pretty=%an").strip(), "tfm-refactor")

    def test_the_copy_reflects_uncommitted_changes_of_the_project(self):
        project = self.projects / "alpha"
        (project / ".gitignore").write_text("gen/\n*.log\n", encoding="utf-8")
        (project / "src/Old.java").write_text("class Old {}\n", encoding="utf-8")
        (project / "src/Staged.java").write_text("class Staged {}\n", encoding="utf-8")
        init_repo(project)
        (project / SOURCE).write_text("class A { int local; }\n", encoding="utf-8")
        (project / "src/Old.java").unlink()
        (project / "src/Staged.java").write_text("class Staged { int x; }\n", encoding="utf-8")
        git(project, "add", "src/Staged.java")
        for new in ("src/sub dir/Año.java", "gen/Generated.java", "gen/Generated.class", "run.log"):
            (project / new).parent.mkdir(exist_ok=True)
            (project / new).write_text("class N {}\n", encoding="utf-8")
        before = git(project, "status", "--porcelain")

        copy = self.ensure(only=["alpha"])["alpha"]

        def java_files(root):
            return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*.java")}
        self.assertEqual(java_files(copy), java_files(project))
        self.assertIn("gen/Generated.java", java_files(copy))     # ignorado, pero se escanea
        self.assertFalse((copy / "gen/Generated.class").exists())
        self.assertFalse((copy / "run.log").exists())
        self.assertTrue(is_clean(copy))
        self.assertEqual(commit_subjects(copy)[1:], ["initial"])  # los cambios, en su commit
        self.assertEqual(git(project, "status", "--porcelain"), before)

        # los ficheros que git ignora también se pueden restaurar
        (copy / "gen/Generated.java").write_text("roto", encoding="utf-8")
        workspace.git_restore(copy, "gen/Generated.java")
        self.assertEqual(java_files(copy), java_files(project))

    def test_a_nested_repository_is_reported(self):
        init_repo(self.projects / "alpha")
        nested = self.projects / "alpha" / "lib" / "nested"
        nested.mkdir(parents=True)
        (nested / "B.java").write_text("class B {}\n", encoding="utf-8")
        init_repo(nested)
        with captured_output() as output:
            workspace.ensure_workspace(str(self.projects), str(self.work), only=["alpha"])
        self.assertIn("lib/nested", output.getvalue())
        self.assertTrue(is_clean(self.work / "alpha"))

    def test_a_commit_only_includes_the_refactored_file(self):
        copy = self.ensure()["alpha"]
        (copy / SOURCE).write_text("class A { int x; }\n", encoding="utf-8")
        (copy / "target").mkdir()
        (copy / "target/A.class").write_text("binario", encoding="utf-8")
        (copy / "report.txt").write_text("informe", encoding="utf-8")
        git(copy, "add", "report.txt")
        with captured_output():
            workspace.git_commit(copy, "refactor: prueba", SOURCE.replace("/", "\\"))
        self.assertEqual(git(copy, "show", "--name-only", "--format=", "HEAD").split(), [SOURCE])

    def test_leftovers_of_an_interrupted_run_are_removed(self):
        (self.projects / "alpha" / ".gitignore").write_text("target/\n", encoding="utf-8")
        copy = self.ensure()["alpha"]
        self.assertEqual(workspace.clean_leftovers(copy), [])
        (copy / SOURCE).write_text("a medias", encoding="utf-8")
        for path in ("reports/r.txt", "target/A.class"):
            (copy / path).parent.mkdir()
            (copy / path).write_text("x", encoding="utf-8")
        self.assertEqual(len(workspace.clean_leftovers(copy)), 2)
        self.assertTrue(is_clean(copy))
        self.assertFalse((copy / "reports").exists())
        self.assertTrue((copy / "target/A.class").exists())   # compilación ignorada: se conserva
        self.assertIn("alpha", (copy / SOURCE).read_text(encoding="utf-8"))

    def test_leftovers_are_only_removed_from_a_working_copy(self):
        init_repo(self.projects)
        with self.assertRaises(FileNotFoundError):
            workspace.clean_leftovers(self.projects / "alpha")


if __name__ == "__main__":
    unittest.main()
