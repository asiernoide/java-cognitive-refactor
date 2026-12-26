"""
Exporta ejemplos antes/después de los refactors aceptados, en Markdown o LaTeX.

El código sale de los commits `refactor:` de las copias de trabajo y las métricas, del log.
Si hay informes de `validate_refactors.py` (data/validation_*.csv), se usan para saber qué
refactors compilan.

Sin filtros elige, por cada técnica, los que más reducen la complejidad sin aumentar la
ciclomática, y además los casos problemáticos: no compila, rompe tests, o baja la CC pero
sube la ciclomática.

Uso:
    python export_examples.py [--run-id ID] [--project P] [--technique T] [--per-group 1]
                              [--max-lines 60] [--format markdown|latex] [--out FICHERO]
"""

import argparse
import csv
import subprocess
import sys
import tempfile
import textwrap
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from lib import ast_analyzer as ast
from lib import candidates, config, refactor_log
from metrics_classifier import TARGETS
from refactor_loop import extract_source
from validate_refactors import Refactor, read_refactors

NAMES = {"refactor_extract_method": "Extract Method",
         "refactor_collapse_ifs_with_and": "Colapsar if con &&",
         "refactor_lambda_map": "Lambda Map", "refactor_lambda_filter_map": "Lambda Filter + Map",
         "refactor_lambda_reduce": "Lambda Reduce"}


@dataclass
class Example:
    refactor: Refactor
    copy: Path                      # copia de trabajo donde está el commit
    cyclo_before: int | None = None
    cyclo_after: int | None = None
    group: str = ""
    before: str = ""
    after: str = ""

    @property
    def delta_cc(self) -> int:
        after = self.refactor.cc_total if self.refactor.cc_total is not None else self.refactor.cc_after
        return self.refactor.cc_before - after

    @property
    def delta_cyclo(self) -> int | None:
        if self.cyclo_before is None or self.cyclo_after is None:
            return None
        return self.cyclo_after - self.cyclo_before

    @property
    def problem(self) -> str | None:
        if self.refactor.compiles == "no":
            return "no compila"
        if self.refactor.tests_pass == "no":
            return "rompe tests"
        if self.delta_cc > 0 and (self.delta_cyclo or 0) > 0:
            return "baja la CC pero sube la ciclomática"
        return None


# ---------------------------------------------------------------------------
# Carga y selección
# ---------------------------------------------------------------------------

def load_examples(work_dir: Path, log: Path, validations: list[Path],
                  project: str | None = None) -> list[Example]:
    """Refactors aceptados de las copias, con las métricas del log y la validación."""
    decisions = {}
    if log.exists():
        for e in refactor_log.without_dry_runs(refactor_log.read_log(log)):
            if refactor_log.event_of(e) == refactor_log.DECISION and e.get("status") == "kept":
                decisions[e["project"], e["file"], e.get("signature")] = e
    validated = {}
    for path in validations:
        with open(path, encoding="utf-8", newline="") as f:
            validated.update({row["commit"]: row for row in csv.DictReader(f)})

    examples = []
    for copy in sorted(p for p in work_dir.iterdir() if (p / ".git").exists()):
        if project and copy.name != project:
            continue
        for refactor in read_refactors(copy, copy.name):
            decision = decisions.get((copy.name, refactor.file, refactor.signature), {})
            row = validated.get(refactor.commit, {})
            refactor.compiles = row.get("compiles", "")
            refactor.tests_pass = row.get("tests_pass", "")
            refactor.detail = row.get("detail", "")
            refactor.cc_total = int(row["cc_total"]) if row.get("cc_total") else None
            examples.append(Example(refactor, copy, decision.get("base_cyclo"),
                                    refactor_log.chosen_metric(decision, "cyclo")))
    return examples


def choose(examples: list[Example], per_group: int, technique: str | None, max_lines: int) -> list[Example]:
    """Ejemplos por grupo: los mejores de cada técnica y los de cada problema."""
    groups = defaultdict(list)
    for example in examples:
        if technique and example.refactor.technique != technique:
            continue
        if example.problem:
            groups[f"Problemático: {example.problem}"].append(example)
        elif example.delta_cc > 0:
            groups[f"Exitoso: {NAMES.get(example.refactor.technique, example.refactor.technique)}"] \
                .append(example)
    chosen = []
    for group in sorted(groups):
        taken = 0
        # los que más reducen; a igualdad, el orden de los commits
        for example in sorted(groups[group], key=lambda e: -e.delta_cc):
            if taken == per_group:
                break
            if read_code(example) and max(example.before.count("\n"), example.after.count("\n")) <= max_lines:
                example.group = group
                chosen.append(example)
                taken += 1
        if not taken:
            print(f"[AVISO] {group}: ningún ejemplo de {max_lines} líneas o menos "
                  f"(de {len(groups[group])}); prueba con --max-lines", file=sys.stderr)
    return chosen


def read_code(example: Example) -> bool:
    """Lee el método antes y después (con los métodos nuevos). False si no se puede."""
    refactor = example.refactor
    with tempfile.TemporaryDirectory() as tmp:
        versions = []
        for name, revision in (("before", f"{refactor.commit}~1"), ("after", refactor.commit)):
            path = Path(tmp) / f"{name}.java"
            shown = subprocess.run(["git", "-C", str(example.copy), "show", f"{revision}:{refactor.file}"],
                                   capture_output=True)
            if shown.returncode != 0:
                return False
            path.write_bytes(shown.stdout)
            try:
                versions.append((path, ast.analyze_all_methods(str(path))))
            except ast.AnalyzerError:
                return False
        (old_path, old), (new_path, new) = versions
        known = {candidates.method_id(m) for m in old}
        own = [m for m in old if m["method_signature"] == refactor.signature
               and int(m["cognitive_complexity"]) == refactor.cc_before]
        if len(own) != 1:
            return False
        main = candidates.find_method(new, candidates.method_id(own[0]))
        if main is None:
            return False
        helpers = sorted((m for m in new if candidates.method_id(m) not in known),
                         key=lambda m: m["method_start_line"])
        example.before = textwrap.dedent(extract_source(old_path, own[0])).rstrip()
        example.after = "\n\n".join(textwrap.dedent(extract_source(new_path, m)).rstrip()
                                    for m in [main, *helpers])
    return True


# ---------------------------------------------------------------------------
# Salida
# ---------------------------------------------------------------------------

def _metrics(example: Example) -> str:
    after = example.refactor.cc_before - example.delta_cc
    text = f"CC {example.refactor.cc_before} → {after}"
    if example.delta_cyclo is not None:
        text += f"; ciclomática {example.cyclo_before} → {example.cyclo_after}"
    if example.refactor.compiles:
        text += "; compila" if example.refactor.compiles == "sí" else "; no compila"
    return text


def to_markdown(examples: list[Example]) -> str:
    parts = ["# Ejemplos de refactors\n"]
    for e in examples:
        r = e.refactor
        parts.append(f"## {e.group}\n\n`{r.signature}` de `{r.project}/{r.file}` "
                     f"({NAMES.get(r.technique, r.technique)}, commit `{r.commit[:10]}`)\n\n{_metrics(e)}\n")
        if e.problem and r.detail:
            parts.append(f"> {r.detail}\n")
        parts.append(f"**Antes**\n\n```java\n{e.before}\n```\n\n**Después**\n\n```java\n{e.after}\n```\n")
    return "\n".join(parts)


_TEX = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_",
        "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
        "→": r"$\rightarrow$", "<": r"\textless{}", ">": r"\textgreater{}"}


def _tex(text: str) -> str:
    return "".join(_TEX.get(c, c) for c in text)


def to_latex(examples: list[Example]) -> str:
    """Un `lstlisting` para el antes y otro para el después de cada ejemplo."""
    parts = ["% Requiere el paquete listings. Con tildes en el código, usa listingsutf8 o `literate`."]
    for i, e in enumerate(examples, 1):
        r = e.refactor
        where = f"{Path(r.file).name}, {r.project}"
        # las llaves protegen las comas y los corchetes de la firma
        for moment, code in (("antes", e.before), ("despues", e.after)):
            title = f"{e.group}: {r.signature} ({where}), {moment.replace('despues', 'después')}"
            caption = _tex(title + (f". {_metrics(e)}." if moment == "despues" else "."))
            parts.append(f"\\begin{{lstlisting}}[language=Java, caption={{{caption}}}, "
                         f"label={{lst:ejemplo{i}-{moment}}}]\n{code}\n\\end{{lstlisting}}")
    return "\n\n".join(parts) + "\n"


def parse_args():
    parser = argparse.ArgumentParser(description="Exporta ejemplos antes/después de refactors")
    parser.add_argument("--run-id", type=refactor_log.check_run_id, help="Ejecución del bucle")
    parser.add_argument("--project", help="Solo este proyecto")
    parser.add_argument("--technique", choices=[t.removeprefix("refactor_") for t in TARGETS])
    parser.add_argument("--per-group", type=int, default=1,
                        help="Ejemplos por técnica y por tipo de problema (def. 1)")
    parser.add_argument("--max-lines", type=int, default=60,
                        help="Líneas máximas del método, antes y después (def. 60)")
    parser.add_argument("--log", type=Path, help="Log de la ejecución (def: el de --run-id)")
    parser.add_argument("--validation", type=Path, nargs="*",
                        help="Informes de validate_refactors.py (def: los de la ejecución en DATA_DIR)")
    parser.add_argument("--format", choices=("markdown", "latex"), default="markdown")
    parser.add_argument("--out", type=Path, help="Fichero de salida (def: salida estándar)")
    return parser.parse_args()


def main():
    args = parse_args()
    cfg = config.load()
    try:
        ast.check_requirements()
    except ast.AnalyzerError as e:
        sys.exit(f"ERROR: {e}")
    work_dir = cfg.work_dir / args.run_id if args.run_id else cfg.work_dir
    if not work_dir.is_dir():
        sys.exit(f"ERROR: no hay copias de trabajo en {work_dir}")
    log = args.log or refactor_log.log_path(cfg.data_dir, args.run_id)
    validations = args.validation
    if validations is None:
        prefix = f"validation_{args.run_id}_" if args.run_id else "validation_"
        validations = sorted(cfg.data_dir.glob(f"{prefix}*.csv"))
    if not log.exists():
        print(f"[AVISO] no existe {log}: sin datos de ciclomática", file=sys.stderr)

    examples = load_examples(work_dir, log, validations, args.project)
    technique = f"refactor_{args.technique}" if args.technique else None
    chosen = choose(examples, args.per_group, technique, args.max_lines)
    if not chosen:
        sys.exit("No hay refactors aceptados que cumplan los criterios.")
    text = to_latex(chosen) if args.format == "latex" else to_markdown(chosen)
    refactor_log.write_output(text, args.out)
    print(f"{len(chosen)} ejemplos de {len(examples)} refactors aceptados", file=sys.stderr)


if __name__ == "__main__":
    main()
