"""
Cuánto cambian los resultados al repetir una ejecución sobre los mismos métodos.

Compara dos a dos los logs que se le pasan, método a método, y separa los pares que usan la
misma configuración (estabilidad del LLM) de los que usan otra (p. ej. otro modelo). La
configuración sale de la cabecera de cada log.

Uso:
    python -m lib.run_variability LOG LOG [LOG ...] [--labels A B ...]
                                  [--cc-threshold 15] [--format text|csv|latex] [--out FICHERO]
"""

import argparse
from collections import defaultdict
from itertools import combinations
from pathlib import Path
from statistics import mean, stdev

from lib import refactor_log
from lib.refactor_log import CANDIDATE, method_key

# Parámetros que definen una configuración (los de la cabecera que cambian el resultado)
SETTINGS = [k for k in refactor_log.RESULT_SETTINGS if k != "seed"] + ["base_url"]


def outcomes(entries: list[dict]) -> dict:
    """Resultado de cada método que llega al LLM: técnica aplicada (o None), métricas antes y
    después, técnicas probadas y válidas, y la decisión del log."""
    entries = refactor_log.without_dry_runs(entries)
    valid, tried = defaultdict(set), defaultdict(set)
    for e in entries:
        if refactor_log.event_of(e) == CANDIDATE and method_key(e) is not None:
            candidate = (e.get("step", 1), e.get("technique"))
            tried[method_key(e)].add(candidate)
            if e.get("valid") is True:
                valid[method_key(e)].add(candidate)
    result = {}
    for key, d in refactor_log.final_decisions(entries).items():
        if d.get("status") in ("no_technique", "no_file", "not_found"):
            continue  # no llegan al LLM: siempre coinciden y ocultarían las diferencias
        accepted = d.get("status") == refactor_log.ACCEPTED
        final = {metric: refactor_log.chosen_metric(d, metric) if accepted else d.get(f"base_{metric}")
                 for metric in ("cc", "cyclo")}
        result[key] = {
            "technique": d.get("technique") if accepted else None,
            "base_cc": _number(d.get("base_cc")), "final_cc": _number(final["cc"]),
            "base_cyclo": _number(d.get("base_cyclo")), "final_cyclo": _number(final["cyclo"]),
            "max_cc": _number(d.get("chosen_max_cc") if accepted else d.get("base_cc")),
            "delta_cc": int(d["base_cc"]) - int(final["cc"]) if accepted else 0,
            "valid": valid[key], "tried": tried[key], "decision": d}
    return result


def _number(value) -> int | None:
    return None if value is None else int(value)


def configuration(entries: list[dict]) -> tuple | None:
    """Configuración del log según su cabecera (None en los logs v1, que no la tienen)."""
    header = refactor_log.last_run_config(entries)
    return None if header is None else tuple(header.get(k) for k in SETTINGS)


def compare(a: dict, b: dict) -> dict | None:
    """Coincidencia entre dos ejecuciones, sobre los métodos que están en las dos."""
    common = sorted(a.keys() & b.keys())
    if not common:
        return None
    pairs = [(a[k], b[k]) for k in common]
    both = [(x, y) for x, y in pairs if x["technique"] and y["technique"]]
    techniques = [(t in x["valid"], t in y["valid"]) for x, y in pairs for t in x["tried"] | y["tried"]]
    percent = lambda hits: 100.0 * mean(hits) if hits else None
    return {"methods": len(common),
            "same_decision": percent([bool(x["technique"]) == bool(y["technique"]) for x, y in pairs]),
            "same_technique": percent([x["technique"] == y["technique"] for x, y in both]),
            "same_validity": percent([x == y for x, y in techniques]),
            "same_delta": percent([x["delta_cc"] == y["delta_cc"] for x, y in pairs]),
            "delta_difference": float(mean(abs(x["delta_cc"] - y["delta_cc"]) for x, y in pairs))}


COMPARISON_ROWS = [
    ("methods", "Métodos en común"),
    ("same_decision", "Misma decisión: aceptar o no (%)"),
    ("same_technique", "Misma técnica, si aceptan las dos (%)"),
    ("same_validity", "Parejas método-técnica igual de válidas (%)"),
    ("same_delta", "Mismo ΔCC (%)"),
    ("delta_difference", "Diferencia media de ΔCC por método"),
]


def comparison_table(labels: list[str], logs: list[list[dict]]) -> tuple[list[str], list[list]]:
    """Una columna por par y, si hay varios de un tipo, su media."""
    runs = [outcomes(entries) for entries in logs]
    configs = [configuration(entries) for entries in logs]
    columns, results, kinds = [], [], []
    for i, j in combinations(range(len(logs)), 2):
        result = compare(runs[i], runs[j])
        if result is None:
            continue
        columns.append(f"{labels[i]} / {labels[j]}")
        results.append(result)
        same = configs[i] is not None and configs[i] == configs[j]
        kinds.append("misma configuración" if same else "otra configuración")
    for kind in sorted(set(kinds)):
        group = [r for r, k in zip(results, kinds) if k == kind]
        if len(group) > 1:
            columns.append(f"Media, {kind}")
            results.append({key: float(mean(values)) if (values := [r[key] for r in group if r[key] is not None])
                            else None for key, _label in COMPARISON_ROWS})
    return columns, [["Configuración", *(k.split()[0] for k in kinds), *[None] * (len(columns) - len(kinds))],
                     *([label, *(r[key] for r in results)] for key, label in COMPARISON_ROWS)]


def runs_table(labels: list[str], logs: list[list[dict]], cc_threshold: int) -> tuple[list[str], list[list]]:
    """Resultados de cada ejecución sobre los métodos que están en todas, con media y desviación."""
    runs = [outcomes(entries) for entries in logs]
    common = set.intersection(*(set(r) for r in runs))
    rows = {"Métodos en todas": [len(common)] * len(runs),
            "Aceptados": [sum(bool(r[k]["technique"]) for k in common) for r in runs],
            "Σ ΔCC": [sum(r[k]["delta_cc"] for k in common) for r in runs],
            f"Con CC ≤ {cc_threshold} al final": [
                sum(r[k]["final_cc"] is not None and r[k]["final_cc"] <= cc_threshold for k in common)
                for r in runs]}
    return [*labels, "Media", "Desv. típica"], [
        [name, *values, float(mean(values)), float(stdev(values))] for name, values in rows.items()]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Variabilidad entre ejecuciones sobre los mismos métodos")
    parser.add_argument("logs", nargs="+", type=Path, help="Logs de las ejecuciones (dos o más)")
    parser.add_argument("--labels", nargs="+", help="Nombre de cada log (def: el del fichero)")
    parser.add_argument("--cc-threshold", type=int, default=15)
    parser.add_argument("--format", choices=("text", "csv", "latex"), default="text")
    parser.add_argument("--out", type=Path, help="Fichero de salida (def: salida estándar)")
    args = parser.parse_args(argv)
    labels = args.labels or [p.stem.removeprefix("refactor_log_") for p in args.logs]
    if len(args.logs) < 2 or len(labels) != len(args.logs):
        parser.error("hacen falta dos logs o más y, con --labels, un nombre para cada uno")
    logs = [refactor_log.read_log(p) for p in args.logs]
    if not set.intersection(*(set(outcomes(entries)) for entries in logs)):
        parser.error("los logs no tienen ningún método en común")
    text = "\n".join(refactor_log.render_table(*table, args.format) for table in (
        runs_table(labels, logs, args.cc_threshold), comparison_table(labels, logs)))
    refactor_log.write_output(text, args.out)


if __name__ == "__main__":
    main()
