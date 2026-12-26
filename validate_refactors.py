"""
Validación funcional de los refactors aceptados: ¿compilan?, ¿pasan los tests?, ¿los tests
ejecutan el método?

Cada refactor aceptado es un commit `refactor:` de la copia de trabajo (out/<proyecto>). El
script los aplica sobre el código original en una copia aparte, sin tocar out/ ni projects/:

1. Comprueba que el original compila. Aplica los refactors en grupos; si un grupo no compila
   lo parte por la mitad hasta dar con los culpables, que se retiran para no estropear la
   comprobación de los siguientes.
2. Con --tests, ejecuta la suite sobre el original (los tests que ya fallan ahí, p. ej. por
   depender de servicios externos, se excluyen) y sobre los refactors que compilan, y busca
   igual qué refactor rompe cada test. Con JaCoCo mide qué métodos ejecutan los tests.

Salida: data/validation[_<run-id>]_<proyecto>.csv, una fila por refactor, y un resumen por
técnica.

Uso:
    python validate_refactors.py --project <p> [--run-id ID] [--sample N] [--tests]
                                 [--compile-cmd CMD] [--test-cmd CMD] [--offline]
"""

import argparse
import csv
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from lib import ast_analyzer as ast
from lib import build_tool, candidates, config, coverage, refactor_log, workspace

_SUBJECT = re.compile(r"refactor: (?P<technique>\S+) CC (?P<before>\d+)->(?P<after>\d+) "
                      r"(?P<file>.+?\.java) (?P<signature>.+)")
YES, NO, UNKNOWN = "sí", "no", ""


@dataclass
class Refactor:
    """Un refactor aceptado y lo que se sabe de él. `UNKNOWN` = no comprobado."""
    project: str
    commit: str
    technique: str
    file: str
    signature: str
    cc_before: int
    cc_after: int
    cc_total: int | None = None             # CC medida ahora, con todos los métodos nuevos
    new_methods: int | None = None
    compiles: str = UNKNOWN
    covered_pct: float | None = None        # % de líneas del método que ejecutan los tests
    tests_pass: str = UNKNOWN
    detail: str = ""                        # error de compilación, tests rotos o motivo


@dataclass
class Validation:
    """Resultado de validar un proyecto."""
    refactors: list[Refactor] = field(default_factory=list)
    excluded_tests: list[str] = field(default_factory=list)   # ya fallan en el original
    tests_run: int = 0


# ---------------------------------------------------------------------------
# Refactors de una copia de trabajo
# ---------------------------------------------------------------------------

def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=check)


def read_refactors(copy: Path, project: str) -> list[Refactor]:
    """Refactors aceptados de una copia, del más antiguo al más reciente."""
    log = git(copy, "log", "--reverse", "--author=tfm-refactor", "--grep=^refactor: ",
              "--format=%H%x09%s").stdout
    refactors = []
    for line in log.splitlines():
        commit, subject = line.split("\t", 1)
        m = _SUBJECT.fullmatch(subject)
        if m:
            refactors.append(Refactor(project, commit, "refactor_" + m["technique"], m["file"],
                                      m["signature"], int(m["before"]), int(m["after"])))
    return refactors


def measure_refactor(copy: Path, refactor: Refactor) -> None:
    """Vuelve a medir el refactor con todos los métodos que añade (en los logs anteriores a la
    v2 solo se medían con Extract Method)."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            methods = []
            for revision in (f"{refactor.commit}~1", refactor.commit):
                source = Path(tmp) / f"{len(methods)}.java"
                source.write_bytes(subprocess.run(
                    ["git", "-C", str(copy), "show", f"{revision}:{refactor.file}"],
                    capture_output=True, check=True).stdout)
                methods.append(ast.analyze_all_methods(str(source)))
            before, after = methods
            changed = [candidates.method_id(m) for m in before
                       if m["method_signature"] == refactor.signature
                       and int(m["cognitive_complexity"]) == refactor.cc_before]
            if len(changed) != 1:
                return  # la firma se repite en varias clases del fichero
            result = candidates.measure(before, after, changed[0])
            refactor.cc_total, refactor.new_methods = result["cc"], result["new_method_count"]
        except (ast.AnalyzerError, candidates.InvalidCandidate, subprocess.CalledProcessError) as e:
            refactor.detail = f"no se pudo volver a medir: {e}"


# ---------------------------------------------------------------------------
# Comprobación por grupos
# ---------------------------------------------------------------------------

class Sandbox:
    """Clon de la copia de trabajo, en el código original, donde se aplican los refactors."""

    def __init__(self, copy: Path, folder: Path, first: Refactor):
        self.path = folder
        base = git(copy, "rev-parse", f"{first.commit}~1").stdout.strip()
        if (folder / ".git").exists():
            git(folder, "fetch", "--quiet", str(copy.resolve()), "HEAD")
        else:
            folder.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "--quiet", "--no-checkout", str(copy.resolve()),
                            str(folder)], check=True)
        self.reset(base)

    @property
    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD").stdout.strip()

    def reset(self, commit: str) -> None:
        # lo compilado se queda: la siguiente compilación es incremental
        git(self.path, "checkout", "--quiet", "--force", "--detach", commit)

    def apply(self, refactor: Refactor) -> bool:
        """Aplica un refactor sobre el estado actual; False si depende de uno retirado."""
        # ignore-space-at-eol: los commits antiguos pueden cambiar los saltos de todo el fichero
        if git(self.path, *workspace.IDENTITY, "cherry-pick", "--allow-empty",
               "-Xignore-space-at-eol", refactor.commit, check=False).returncode == 0:
            return True
        git(self.path, "cherry-pick", "--abort", check=False)
        return False


def find_culprits(sandbox: Sandbox, refactors: list[Refactor], check, on_result) -> None:
    """Aplica los refactors por grupos sobre el estado actual y deja aplicados solo los buenos.

    `check(grupo)` devuelve None si el estado es correcto o el motivo del fallo. Llama a
    `on_result(refactor, motivo)` con cada refactor resuelto (motivo None = correcto).
    """
    if not refactors:
        return
    start = sandbox.head
    applied = []
    for refactor in refactors:
        if sandbox.apply(refactor):
            applied.append(refactor)
        else:
            on_result(refactor, UNKNOWN)
    problem = check(applied) if applied else None
    if problem is None:
        for refactor in applied:
            on_result(refactor, None)
        return
    sandbox.reset(start)
    if len(applied) == 1:
        on_result(applied[0], problem)
        return
    middle = len(applied) // 2
    find_culprits(sandbox, applied[:middle], check, on_result)
    find_culprits(sandbox, applied[middle:], check, on_result)


# ---------------------------------------------------------------------------
# Compilación y tests
# ---------------------------------------------------------------------------

def compile_error(output: str) -> str:
    """Primera línea del compilador que explica el fallo."""
    lines = [line.strip() for line in output.splitlines()]
    errors = [line for line in lines if re.search(r"\.java:?\[?\d*.*error|\.java:\[\d+", line)
              or line.startswith(("error:", "[ERROR]"))]
    precise = [line for line in errors if ".java" in line]
    return next(iter(precise or errors or [line for line in reversed(lines) if line]), "")[:300]


class Validator:
    def __init__(self, copy: Path, sandbox_dir: Path, tools_dir: Path, project: str, args):
        self.copy, self.sandbox_dir, self.tools_dir = copy, sandbox_dir, tools_dir
        self.project, self.args = project, args
        self.result = Validation()

    # --- comandos ---
    def _compile(self, refactors: list[Refactor] | None = None) -> str | None:
        files = [r.file for r in refactors] if refactors else None
        cmd = split_command(self.args.compile_cmd) if self.args.compile_cmd \
            else self.tool.compile_command(files)
        r = build_tool.run(cmd, self.sandbox.path, self.args.timeout)
        print(f"    compilación de {len(refactors)} refactors" if refactors
              else "    compilación del original", f"({r.seconds:.0f} s):", "ok" if r.ok else "falla")
        if r.ok:
            return None
        return compile_error(r.output).replace(f"{self.sandbox.path.resolve()}{os.sep}", "") \
            or "falla la compilación"

    def _test(self, classes: list[str] | None = None, env: dict | None = None) -> dict[str, bool]:
        build_tool.clear_test_reports(self.sandbox.path)
        cmd = split_command(self.args.test_cmd) if self.args.test_cmd else self.tool.test_command(classes)
        r = build_tool.run(cmd, self.sandbox.path, self.args.timeout, env)
        results = build_tool.read_test_reports(self.sandbox.path)
        print(f"    tests ({r.seconds:.0f} s): {sum(results.values())} pasan, "
              f"{len(results) - sum(results.values())} fallan")
        if not results:
            raise build_error("los tests no se han podido ejecutar", r.output)
        return results

    # --- fases ---
    def run(self) -> Validation:
        refactors = read_refactors(self.copy, self.project)
        self.result.refactors = select_sample(refactors, self.args.sample, self.args.seed)
        if not refactors:
            return self.result
        print(f"{self.project}: {len(self.result.refactors)} de {len(refactors)} refactors aceptados")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda r: measure_refactor(self.copy, r), self.result.refactors))

        self.sandbox = Sandbox(self.copy, self.sandbox_dir, refactors[0])
        self.tool = build_tool.detect(self.sandbox.path, self.args.offline)
        if self.tool is None and not self.args.compile_cmd:
            sys.exit(f"ERROR: {self.project} no tiene pom.xml, build.gradle ni build.xml en la raíz; "
                     f"indica cómo compilarlo con --compile-cmd")
        problem = self._compile()
        if problem:
            sys.exit(f"ERROR: el código original de {self.project} no compila, así que no se puede "
                     f"validar nada:\n  {problem}\nComprueba el JDK y las dependencias o usa "
                     f"--compile-cmd")
        original = self.sandbox.head
        if self.args.tests:
            baseline = self._run_baseline_tests()
            self.sandbox.reset(original)

        find_culprits(self.sandbox, self.result.refactors, self._compile, self._on_compiled)
        if self.args.tests:
            self._find_broken_tests(original, baseline)
        return self.result

    def _on_compiled(self, refactor: Refactor, problem: str | None) -> None:
        if problem == UNKNOWN:
            refactor.detail = "no se puede aplicar sin otro refactor que no compila"
            return
        refactor.compiles = NO if problem else YES
        if problem:
            refactor.detail = problem

    def _run_baseline_tests(self) -> set[str]:
        """Suite sobre el original: devuelve los tests que pasan y anota la cobertura."""
        data = self.sandbox.path.parent / f"{self.sandbox.path.name}.exec"
        data.unlink(missing_ok=True)
        try:
            agent, cli = coverage.get_jars(self.tools_dir)
            results = self._test(env=coverage.agent_environment(agent, data))
            self._annotate_coverage(coverage.read_lines(cli, data, self.sandbox.path))
        except coverage.CoverageError as e:
            print(f"  [AVISO] sin datos de cobertura: {e}")
            results = self._test()
        self.result.excluded_tests = sorted(name for name, ok in results.items() if not ok)
        self.result.tests_run = len(results)
        return {name for name, ok in results.items() if ok}

    def _annotate_coverage(self, lines: coverage.Lines) -> None:
        for refactor in self.result.refactors:
            path = self.sandbox.path / refactor.file
            found = [m for m in ast.analyze_all_methods(str(path))
                     if m["method_signature"] == refactor.signature]
            if len(found) == 1:
                refactor.covered_pct = coverage.method_coverage(
                    lines, refactor.file, found[0]["method_start_line"], found[0]["method_end_line"])

    def _find_broken_tests(self, original: str, baseline: set[str]) -> None:
        """Busca qué refactors rompen tests que pasaban en el original."""
        compiled = [r for r in self.result.refactors if r.compiles == YES]
        if not compiled or not baseline:
            return
        suspects: set[str] = set()

        def check(group: list[Refactor]) -> str | None:
            results = self._test(sorted({name.split("#")[0] for name in suspects}) or None)
            broken = sorted(name for name, ok in results.items() if not ok and name in baseline)
            suspects.update(broken)   # a partir de aquí basta con repetir estas clases
            return ", ".join(broken[:5]) + (f" y {len(broken) - 5} más" if len(broken) > 5 else "") \
                if broken else None

        def on_result(refactor: Refactor, problem: str | None) -> None:
            if problem == UNKNOWN:
                return
            refactor.tests_pass = NO if problem else YES
            if problem:
                refactor.detail = f"rompe {problem}"

        self.sandbox.reset(original)
        find_culprits(self.sandbox, compiled, check, on_result)


def split_command(command: str, windows: bool = os.name == "nt") -> list[str]:
    """Separa un comando en argumentos y quita las comillas. En Windows la barra invertida
    forma parte de las rutas."""
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    if windows:
        lexer.escape = ""
    return list(lexer)


def build_error(message: str, output: str) -> SystemExit:
    tail = "\n  ".join(line for line in output.splitlines()[-15:] if line.strip())
    return SystemExit(f"ERROR: {message}:\n  {tail}")


def select_sample(refactors: list[Refactor], size: int | None, seed: int) -> list[Refactor]:
    """Muestra aleatoria reproducible, en el orden en que se aplicaron."""
    if size is None or size >= len(refactors):
        return refactors
    chosen = set(random.Random(seed).sample(range(len(refactors)), size))
    return [r for i, r in enumerate(refactors) if i in chosen]


# ---------------------------------------------------------------------------
# Informe
# ---------------------------------------------------------------------------

def write_csv(path: Path, refactors: list[Refactor]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, [x.name for x in fields(Refactor)])
        writer.writeheader()
        writer.writerows(asdict(r) for r in refactors)


def summary_rows(refactors: list[Refactor]) -> list[list]:
    """Recuentos por técnica y total."""
    rows = []
    for technique in [*sorted({r.technique for r in refactors}), None]:
        own = [r for r in refactors if technique in (None, r.technique)]
        covered = [r for r in own if r.covered_pct]
        rows.append([(technique or "TOTAL").removeprefix("refactor_"), len(own),
                     sum(r.compiles == YES for r in own), sum(r.compiles == NO for r in own),
                     sum(r.compiles == UNKNOWN for r in own), len(covered), sum(r.tests_pass == NO for r in own),
                     sum(r.tests_pass == YES for r in covered),
                     sum(bool(r.new_methods) for r in own)])
    return rows


SUMMARY_HEADER = ["técnica", "refactors", "compilan", "no compilan", "sin comprobar", "con tests",
                  "rompen tests", "validados", "añaden métodos"]
_TEST_COLUMNS = (5, 6, 7)


def print_summary(result: Validation, with_tests: bool) -> None:
    rows = [SUMMARY_HEADER, *summary_rows(result.refactors)]
    if not with_tests:  # sin las columnas de tests, que no se han comprobado
        rows = [[c for i, c in enumerate(row) if i not in _TEST_COLUMNS] for row in rows]
    widths = [max(len(str(row[i])) for row in rows) for i in range(len(rows[0]))]
    print()
    for row in rows:
        print("  ".join(str(c).ljust(w) if i == 0 else str(c).rjust(w)
                        for i, (c, w) in enumerate(zip(row, widths))))
    if with_tests:
        print("\n«con tests»: algún test ejecuta el método. «validados»: compilan, los ejecuta algún "
              "test y no rompen ninguno.")
        print(f"Tests ejecutados: {result.tests_run}. Excluidos porque ya fallan en el código "
              f"original: {len(result.excluded_tests)}")
    failed = [r for r in result.refactors if r.compiles == NO or r.tests_pass == NO]
    if failed:
        print("\nRefactors con problemas:")
        for r in failed[:20]:
            print(f"  {r.commit[:10]} {r.technique.removeprefix('refactor_')} {r.file} {r.signature}"
                  f"\n             {r.detail}")
        if len(failed) > 20:
            print(f"  ... y {len(failed) - 20} más en el CSV")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Comprueba si los refactors aceptados compilan y pasan los tests del proyecto")
    parser.add_argument("--project", required=True, help="Proyecto (carpeta en out/)")
    parser.add_argument("--run-id", type=refactor_log.check_run_id,
                        help="Ejecución del bucle: usa las copias de out/<run-id>/")
    parser.add_argument("--sample", type=int, help="Valida solo N refactors elegidos al azar")
    parser.add_argument("--seed", type=int, default=42, help="Semilla de --sample")
    parser.add_argument("--tests", action="store_true",
                        help="Además de compilar, ejecuta los tests y mide la cobertura")
    parser.add_argument("--compile-cmd", help="Comando para compilar, si no sirve el automático")
    parser.add_argument("--test-cmd", help="Comando para ejecutar los tests")
    parser.add_argument("--timeout", type=int, default=1800,
                        help="Segundos máximos de cada compilación o ejecución de tests")
    parser.add_argument("--offline", action="store_true",
                        help="No descarga dependencias (deben estar en la caché de Maven/Gradle)")
    parser.add_argument("--out", type=Path, help="CSV de salida")
    return parser.parse_args()


def main():
    args = parse_args()
    cfg = config.load()
    try:
        ast.check_requirements()
    except ast.AnalyzerError as e:
        sys.exit(f"ERROR: {e}")
    work_dir = cfg.work_dir / args.run_id if args.run_id else cfg.work_dir
    copy = work_dir / args.project
    if not (copy / ".git").exists():
        sys.exit(f"ERROR: no hay copia de trabajo en {copy}")

    name = "_".join(filter(None, ["validation", args.run_id, args.project]))
    out = args.out or cfg.data_dir / f"{name}.csv"
    result = Validator(copy, cfg.work_dir / "_validacion" / (args.run_id or "principal") / args.project,
                       cfg.work_dir / "_validacion" / "jacoco", args.project, args).run()
    if not result.refactors:
        print(f"{args.project} no tiene refactors aceptados.")
        return
    write_csv(out, result.refactors)
    if result.excluded_tests:
        excluded = out.with_name(f"{out.stem}_tests_excluidos.txt")
        excluded.write_text("\n".join(result.excluded_tests) + "\n", encoding="utf-8")
    print_summary(result, args.tests)
    print(f"\nDetalle por refactor: {out}")


if __name__ == "__main__":
    main()
