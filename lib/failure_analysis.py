"""
Por qué no mejora un método: agrupa por causa los métodos que acaban sin refactor.

Lee un log del bucle (v1 o v2) y el dataset clasificado y saca cuatro bloques:

1. Métodos sin refactor, por causa y proyecto (cada método cuenta una vez).
2. Candidatos no válidos, por causa y técnica (cada candidato cuenta una vez).
3. Mediana de las métricas de los métodos de cada causa, frente a los refactorizados.
4. Ejemplos de cada causa, con la ruta y la línea del método.

Uso:
    python -m lib.failure_analysis LOG [--dataset CSV] [--format text|csv|latex]
                                   [--examples 3] [--out FICHERO]
"""

import argparse
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

import pandas as pd

from lib import config, refactor_log
from lib.refactor_log import CANDIDATE, method_key
from lib.techniques import TARGETS, is_alternative
from metrics_classifier import extract_method_conditions

# Motivo registrado en el log -> causa. Vale la primera que coincide.
_CAUSES = [
    ("no parsea o cambia la firma (el log v1 no distingue)", r"no parsea o "),
    ("sintaxis que el analizador no admite", r"not supported|language level"),
    ("respuesta truncada", r"finish_reason=length|JSON sin cerrar"),
    ("error de la API", r"LLM error: (HTTP|Error de conexión)|HTTP \d{3}|Error de conexión|"
                        r"tiempo de espera|se cortó|del proveedor"),
    ("respuesta sin el JSON pedido", r"JSON"),
    ("cambia la firma del método", r"cambi\w+ la firma|la firma cambió"),
    ("no parsea", r"no parsea|[Pp]arse error|Lexical error|Error al parsear"),
    ("altera otros métodos del fichero", r"elimina otros|ya existen en la clase|más de una vez"),
    ("añade métodos que no se pueden medir", r"no se pueden medir"),
    ("respuesta vacía o sin la técnica pedida", r"vacía|no devolvió|no permitida"),
    ("método no localizado", r"no localizado|no se encuentra|no existe"),
]
OTHER = "otra"
REFACTORED = "refactorizado"

METRICS = [("cognitive_complexity", "CC"), ("cyclomatic_complexity", "Ciclomática"), ("loc", "LOC"),
           ("max_if_nesting", "Anidamiento de ifs")]


def cause_of(reason: str | None) -> str:
    """Causa a la que corresponde el motivo registrado en el log."""
    return next((cause for cause, pattern in _CAUSES if re.search(pattern, reason or "")), OTHER)


def _signature_key(entry: dict) -> tuple:
    return entry.get("project"), entry.get("file"), entry.get("signature")


def _without_recommendation(row) -> str:
    """Qué le faltó a un método para tener alguna técnica recomendada."""
    met = [name for name, ok in extract_method_conditions(row).items() if ok]
    if len(met) == 1:
        return f"sin recomendación: a un criterio de Extract Method (cumple «{met[0]}»)"
    return "sin recomendación: ningún criterio" if not met else "sin recomendación"


def _kept_original(candidates: list[dict]) -> str:
    """Por qué no se aplicó ningún candidato válido."""
    reductions = [int(c["base_cc"]) - int(c["candidate_cc"]) for c in candidates
                  if c.get("base_cc") is not None and c.get("candidate_cc") is not None]
    if not reductions:
        return "se mantiene el original: todos superan el límite de ciclomática"
    if max(reductions) <= 0:
        return "se mantiene el original: ningún candidato reduce la CC"
    return "se mantiene el original: baja la CC a costa de la ciclomática"


def explain(entries: list[dict], dataset: pd.DataFrame) -> dict[tuple[str, str, int], str]:
    """{método: causa} de todos los métodos con decisión (REFACTORED si se aplicó un refactor)."""
    entries = refactor_log.without_dry_runs(entries)
    rows = {(r["project"], r["file"], int(r["method_start_line"])): r for _, r in dataset.iterrows()}
    valid, invalid = defaultdict(list), defaultdict(list)
    for e in entries:
        if refactor_log.event_of(e) == CANDIDATE:
            if e.get("valid") is True:
                valid[method_key(e)].append(e)
            else:  # en v1 no llevan la línea, solo la firma
                invalid[_signature_key(e)].append(e)

    causes = {}
    for key, decision in refactor_log.final_decisions(entries).items():
        status = decision.get("status")
        if status == refactor_log.ACCEPTED:
            causes[key] = REFACTORED
        elif status == "no_technique":
            causes[key] = _without_recommendation(rows[key]) if key in rows else "sin recomendación"
        elif status == "keep_original":
            causes[key] = _kept_original(valid[key])
        elif status in ("no_valid_candidate", "llm_error"):
            reasons = Counter(cause_of(e.get("reason")) for e in invalid[_signature_key(decision)])
            cause = reasons.most_common(1)[0][0] if reasons else cause_of(decision.get("reason"))
            causes[key] = f"sin candidato válido: {cause}"
        else:
            causes[key] = f"otros: {status}"
    return causes


def project_table(causes: dict) -> tuple[list[str], list[list]]:
    """Métodos sin refactor por causa y proyecto."""
    projects = sorted({key[0] for key in causes})
    counts = Counter((cause, key[0]) for key, cause in causes.items() if cause != REFACTORED)
    names = sorted({cause for cause, _ in counts})
    rows = [[cause, *(counts[cause, p] for p in projects), sum(counts[cause, p] for p in projects)]
            for cause in names]
    rows.append(["Total", *(sum(row[i] for row in rows) for i in range(1, len(projects) + 2))])
    return [*projects, "Total"], rows


def technique_table(entries: list[dict]) -> tuple[list[str], list[list]]:
    """Candidatos no válidos por causa y técnica, y qué parte son de todos los generados."""
    candidates = [e for e in refactor_log.without_dry_runs(entries)
                  if refactor_log.event_of(e) == CANDIDATE]
    present = {e.get("technique") for e in candidates}
    known = [*(t for t in TARGETS if t in present), *sorted(filter(is_alternative, present))]
    counts = Counter((cause_of(e.get("reason")), e.get("technique")) for e in candidates
                     if e.get("valid") is not True and e.get("technique") in known)
    generated = Counter(e.get("technique") for e in candidates)
    rows = [[cause, *(counts[cause, t] for t in known), sum(counts[cause, t] for t in known)]
            for cause in sorted({cause for cause, _ in counts})]
    failed = [sum(row[i] for row in rows) for i in range(1, len(known) + 2)]
    total = [*(generated[t] for t in known), sum(generated[t] for t in known)]
    rows.append(["Total no válidos", *failed])
    rows.append(["% de los generados", *(100.0 * f / t if t else None for f, t in zip(failed, total))])
    return [*(t.removeprefix("refactor_") for t in known), "Total"], rows


def metrics_table(causes: dict, dataset: pd.DataFrame) -> tuple[list[str], list[list]]:
    """Mediana de las métricas de los métodos de cada causa."""
    values = defaultdict(list)
    for _, row in dataset.iterrows():
        cause = causes.get((row["project"], row["file"], int(row["method_start_line"])))
        if cause:
            values[cause].append(row)
    metrics = [(name, label) for name, label in METRICS if name in dataset.columns]
    order = sorted(values, key=lambda cause: (cause == REFACTORED, cause))
    return (["Métodos", *(label for _, label in metrics)],
            [[cause, len(values[cause]), *(float(median(r[name] for r in values[cause]))
                                           for name, _ in metrics)] for cause in order])


def examples(causes: dict, dataset: pd.DataFrame, size: int) -> str:
    """Primeros `size` métodos de cada causa, de mayor a menor CC."""
    complexity = {(r["project"], r["file"], int(r["method_start_line"])):
                  (int(r["cognitive_complexity"]), r.get("method_signature") or r.get("method_name"))
                  for _, r in dataset.iterrows()}
    grouped = defaultdict(list)
    for key, cause in causes.items():
        if cause != REFACTORED:
            cc, signature = complexity.get(key, (0, ""))
            grouped[cause].append((-cc, key, signature))
    lines = []
    for cause in sorted(grouped):
        lines.append(f"{cause} ({len(grouped[cause])})")
        lines += [f"  {project}/{file}:{line}  {signature}  CC {-cc}"
                  for cc, (project, file, line), signature in sorted(grouped[cause])[:size]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Causas de los métodos que acaban sin refactor")
    parser.add_argument("log", type=Path, help="Log del bucle (refactor_log*.jsonl)")
    parser.add_argument("--dataset", type=Path, default=config.load().classified_dataset,
                        help="Dataset clasificado (def: el de CLASSIFIED_DATASET)")
    parser.add_argument("--format", choices=("text", "csv", "latex"), default="text")
    parser.add_argument("--examples", type=int, default=3, help="Ejemplos por causa (def. 3)")
    parser.add_argument("--out", type=Path, help="Fichero de salida (def: salida estándar)")
    args = parser.parse_args(argv)

    entries = refactor_log.read_log(args.log)
    dataset = pd.read_csv(args.dataset)
    causes = explain(entries, dataset)
    title = {"latex": "% {}\n", "csv": "# {}\n"}.get(args.format, "{}\n")
    blocks = [
        title.format("Métodos sin refactor, por causa y proyecto")
        + refactor_log.render_table(*project_table(causes), args.format),
        title.format("Candidatos no válidos, por causa y técnica")
        + refactor_log.render_table(*technique_table(entries), args.format),
        title.format("Mediana de las métricas, por causa")
        + refactor_log.render_table(*metrics_table(causes, dataset), args.format)]
    if args.examples and args.format == "text":
        blocks.append("Ejemplos\n" + examples(causes, dataset, args.examples))
    refactor_log.write_output("\n".join(blocks), args.out)


if __name__ == "__main__":
    main()
