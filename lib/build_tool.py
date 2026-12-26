"""
Compilar y ejecutar los tests de un proyecto Java con su propia herramienta (Maven, Gradle o
Ant), usando el wrapper del proyecto (`mvnw`, `gradlew`) si lo tiene.
"""

import os
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

_BUILD_FILES = {"mvn": ("pom.xml",), "gradle": ("build.gradle", "build.gradle.kts"),
                "ant": ("build.xml",)}
_WRAPPERS = {"mvn": "mvnw", "gradle": "gradlew"}
_WINDOWS_SUFFIX = {"mvn": ".cmd", "gradle": ".bat"}
# Informes JUnit que dejan Surefire, Gradle y la tarea junit de Ant
_REPORTS = ("**/surefire-reports/TEST-*.xml", "**/build/test-results/**/TEST-*.xml",
            "**/TEST-*.xml")


@dataclass(frozen=True)
class RunResult:
    ok: bool
    output: str
    seconds: float


def run(cmd: list[str], cwd: Path, timeout: int, env: dict | None = None) -> RunResult:
    """Ejecuta un comando y devuelve su salida completa (stdout + stderr)."""
    start = time.monotonic()
    executable = shutil.which(cmd[0]) or cmd[0]  # en Windows, `mvn` es `mvn.cmd`
    try:
        r = subprocess.run([executable, *cmd[1:]], cwd=str(cwd), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           env={**os.environ, **(env or {})})
        ok, output = r.returncode == 0, r.stdout
    except subprocess.TimeoutExpired as e:
        ok, output = False, f"{_text(e.stdout)}\nno ha terminado en {timeout} s"
    except OSError as e:
        ok, output = False, f"no se pudo ejecutar {cmd[0]}: {e}"
    return RunResult(ok, output, time.monotonic() - start)


def _text(output) -> str:
    return output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output or ""


@dataclass(frozen=True)
class BuildTool:
    name: str            # mvn, gradle o ant
    root: Path
    offline: bool = False

    @property
    def _command(self) -> list[str]:
        wrapper = _WRAPPERS.get(self.name)
        if wrapper:
            script = self.root / (wrapper + (_WINDOWS_SUFFIX[self.name] if os.name == "nt" else ""))
            if script.is_file():
                # con sh no hace falta que tenga permiso de ejecución
                return [str(script)] if os.name == "nt" else ["sh", str(script)]
        return [self.name]

    def _modules(self, files: list[str] | None) -> list[str]:
        """Opciones de Maven para trabajar solo con los módulos de esos ficheros."""
        modules = set()
        for file in files or []:
            folder = next((p for p in Path(file).parents if (self.root / p / "pom.xml").is_file()), None)
            if folder is None or folder == Path("."):
                return []
            modules.add(folder.as_posix())
        return ["-pl", ",".join(sorted(modules)), "-am"] if modules else []

    def compile_command(self, files: list[str] | None = None) -> list[str]:
        """Compila el código de producción. Con `files`, solo sus módulos (en Maven)."""
        if self.name == "mvn":
            return [*self._command, "-q", "-B", *(["-o"] if self.offline else []),
                    *self._modules(files), "compile"]
        if self.name == "gradle":
            return [*self._command, "-q", "--console=plain", *(["--offline"] if self.offline else []),
                    "classes"]
        return [*self._command, "-q", self._ant_target("compile", "build", "jar")]

    def test_command(self, classes: list[str] | None = None) -> list[str]:
        """Ejecuta los tests (todos o solo esas clases) sin parar en el primer fallo."""
        if self.name == "mvn":
            chosen = [f"-Dtest={','.join(classes)}", "-DfailIfNoTests=false",
                      "-Dsurefire.failIfNoSpecifiedTests=false"] if classes else []
            return [*self._command, "-B", *(["-o"] if self.offline else []),
                    "-Dmaven.test.failure.ignore=true", *chosen, "test"]
        if self.name == "gradle":
            chosen = [arg for c in classes or [] for arg in ("--tests", c)]
            return [*self._command, "--console=plain", "--continue", "--no-daemon",
                    *(["--offline"] if self.offline else []), "cleanTest", "test", *chosen]
        return [*self._command, self._ant_target("test", "junit", "tests")]

    def _ant_target(self, *names: str) -> str:
        try:
            targets = {t.get("name") for t in ET.parse(self.root / "build.xml").iter("target")}
        except ET.ParseError:
            targets = set()
        return next((n for n in names if n in targets), names[0])


def detect(root: Path, offline: bool = False) -> BuildTool | None:
    """Herramienta de compilación del proyecto, o None si no se reconoce ninguna."""
    for name, files in _BUILD_FILES.items():
        if any((root / f).is_file() for f in files):
            return BuildTool(name, root, offline)
    return None


def has_tests(root: Path) -> bool:
    """Hay código de test en la raíz o en algún módulo."""
    return (root / "test").is_dir() or any(p.is_dir() for p in root.glob("**/src/test"))


def clear_test_reports(root: Path) -> None:
    for report in _report_files(root):
        report.unlink()


def _report_files(root: Path) -> set[Path]:
    return {p for pattern in _REPORTS for p in root.glob(pattern)}


def read_test_reports(root: Path) -> dict[str, bool]:
    """{«clase#test»: pasa} según los informes JUnit; los omitidos no aparecen."""
    results: dict[str, bool] = {}
    for report in _report_files(root):
        try:
            cases = list(ET.parse(report).iter("testcase"))
        except ET.ParseError:
            continue  # proceso de tests interrumpido
        for case in cases:
            if case.find("skipped") is not None:
                continue
            name = f"{case.get('classname')}#{case.get('name')}"
            passed = case.find("failure") is None and case.find("error") is None
            results[name] = results.get(name, True) and passed
    return results
