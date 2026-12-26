"""lib/config.py es la única definición de la configuración: rutas, valores y documentación."""

import json
import os
import re
import subprocess
import sys
import unittest
from dataclasses import fields
from pathlib import Path

from lib import config
from tests.support import FIXTURES, ROOT, TempDirTestCase, requires_java

NAMES = {f.metadata["env"] for f in fields(config.Config)}


class LoadTests(unittest.TestCase):
    def test_relative_paths_start_at_the_root_of_the_repository(self):
        cfg = config.load({"DATA_DIR": "otro/data"})
        self.assertEqual(cfg.data_dir, ROOT / "otro" / "data")
        self.assertEqual(cfg.projects_dir, ROOT / "projects")
        absolute = str(Path(ROOT).parent / "fuera")
        self.assertEqual(config.load({"DATA_DIR": absolute}).data_dir, Path(absolute))

    def test_values_have_their_type_and_empty_means_default(self):
        cfg = config.load({"REFACTOR_CYCLO_PENALTY": "0.5", "REFACTOR_STREAM_FALLBACK": "no",
                           "REFACTOR_SEED": " "})
        self.assertEqual((cfg.cyclo_penalty, cfg.stream_fallback, cfg.seed), (0.5, False, 42))
        # vacío es un valor: no enviar reasoning_effort
        self.assertEqual(config.load({"LLM_REASONING_EFFORT": ""}).llm_reasoning_effort, "")

    def test_a_wrong_value_names_the_variable(self):
        for name, value in (("REFACTOR_SEED", "abc"), ("REFACTOR_MODE", "lotes"),
                            ("SHOW_TERMINAL", "quizá"), ("REFACTOR_RUN_TESTS", "siempre")):
            with self.subTest(name=name), self.assertRaisesRegex(config.ConfigError, name):
                config.load({name: value})


class DocumentationTests(unittest.TestCase):
    """El README y .env.example no se pueden quedar atrás."""

    def test_env_example_has_every_variable_with_its_default(self):
        example = dict(line.split("=", 1) for line in
                       (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
                       if line and not line.startswith("#"))
        self.assertEqual(set(example), NAMES)
        example["LLM_API_KEY"] = ""   # en la plantilla es un texto de relleno
        self.assertEqual(config.load(example), config.load({}))

    def test_the_readme_table_is_up_to_date(self):
        self.assertIn(config.markdown_table(), (ROOT / "README.md").read_text(encoding="utf-8"),
                      "actualiza la tabla del README con: python -m lib.config")

    def test_the_code_only_reads_the_environment_through_config(self):
        names = "|".join(sorted(NAMES))
        reads = re.compile(rf"(getenv|environ)\b.*[\"']({names})[\"']|load_dotenv\(")
        scripts = [*ROOT.glob("*.py"), *(ROOT / "lib").glob("*.py"), *(ROOT / "data").glob("*.py")]
        offenders = [p.name for p in scripts
                     if p.name != "config.py" and reads.search(p.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [])


class ImportTests(TempDirTestCase):
    def test_importing_the_modules_reads_and_writes_nothing(self):
        modules = [p.stem for p in ROOT.glob("*.py")] + [f"lib.{p.stem}" for p in (ROOT / "lib").glob("*.py")
                                                         if p.stem != "__init__"]
        code = ("import dotenv, importlib\n"
                "def forbidden(*a, **k): raise SystemExit('se lee .env al importar')\n"
                "dotenv.load_dotenv = forbidden\n"
                f"for name in {modules}: importlib.import_module(name)\n")
        # valores inválidos: si algún módulo cargase la configuración, fallaría
        env = {**os.environ, "DATA_DIR": str(self.tmp / "data"), "REFACTOR_SEED": "x",
               "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
        result = subprocess.run([sys.executable, "-c", code], cwd=self.tmp, env=env,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.tmp.iterdir()), [])


class AnyDirectoryTests(TempDirTestCase):
    """Los scripts funcionan desde cualquier directorio y todos respetan DATA_DIR."""

    @requires_java
    def test_the_pipeline_runs_from_another_directory(self):
        data, dataset = self.tmp / "data", self.tmp / "salida" / "classified.csv"
        env = {**os.environ, "DATA_DIR": str(data), "CLASSIFIED_DATASET": str(dataset),
               "PROJECTS_DIR": str(FIXTURES), "CC_THRESHOLD": "5",
               "PYTHONIOENCODING": "utf-8"}
        log = self.tmp / "log.jsonl"
        log.write_text(json.dumps({"status": "keep_original"}) + "\n", encoding="utf-8")
        elsewhere = self.tmp / "otro directorio"
        elsewhere.mkdir()
        for script, *args in (["main.py"], ["data/aggregate_method_data.py"],
                              ["metrics_classifier.py"],
                              ["data/build_refactor_dataset.py", "--log", str(log)]):
            result = subprocess.run([sys.executable, str(ROOT / script), *args], cwd=elsewhere, env=env,
                                    capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, f"{script}: {result.stderr}")
        self.assertTrue(dataset.is_file())
        self.assertTrue((data / "refactor_training_dataset.csv").is_file())
        self.assertEqual(list(elsewhere.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
