"""Copias de trabajo (out/): el refactor se hace sobre una copia con git y el proyecto
original no se toca nunca."""

import unittest

from lib import workspace
from tests.support import (TempDirTestCase, captured_output, commit_subjects, git, init_repo,
                           is_clean, known_bug, requires_git)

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

    def ensure(self, only=None):
        with captured_output():
            return dict(workspace.ensure_workspace(str(self.projects), str(self.work), only=only))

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
            workspace.git_commit(copy, "refactor: prueba")
        self.assertEqual(self.ensure()["alpha"], copy)
        self.assertEqual(commit_subjects(copy)[0], "refactor: prueba")

    def test_a_fresh_copy_starts_from_the_project_and_keeps_old_refactors_in_a_branch(self):
        for name in ("alpha", "beta"):   # con y sin historial git en el proyecto
            with self.subTest(project=name):
                if name == "alpha":
                    init_repo(self.projects / name)
                copy = self.ensure(only=[name])[name]
                (copy / SOURCE).write_text("class A { int refactored; }\n", encoding="utf-8")
                with captured_output():
                    workspace.git_commit(copy, "refactor: prueba")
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
            workspace.git_commit(copy, "refactor: identidad")
        self.assertTrue(is_clean(copy))
        self.assertEqual(git(copy, "log", "-1", "--pretty=%an").strip(), "tfm-refactor")

    @known_bug(2)
    def test_the_copy_reflects_uncommitted_changes_of_the_project(self):
        init_repo(self.projects / "alpha")
        (self.projects / "alpha" / SOURCE).write_text("class A { int local; }\n", encoding="utf-8")
        copy = self.ensure(only=["alpha"])["alpha"]
        self.assertEqual((copy / SOURCE).read_text(encoding="utf-8"), "class A { int local; }\n")


if __name__ == "__main__":
    unittest.main()
