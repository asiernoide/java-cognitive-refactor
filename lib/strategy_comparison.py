"""
Compara estrategias de refactorización ejecutadas sobre los mismos métodos: técnicas
recomendadas, dejar que el LLM elija, varios pasos o varias técnicas en una petición
(`REFACTOR_STRATEGY` y `REFACTOR_MAX_STEPS`, ver docs/refactoring-strategies.md).

La primera columna es la referencia. Todas las filas salvo las de coste usan solo los métodos
que están en todos los logs; las de coste suman todas las llamadas de cada log.

Uso:
    python -m lib.strategy_comparison LOG_REFERENCIA LOG [LOG ...] [--labels A B ...]
                                      [--cc-threshold 15] [--format text|csv|latex] [--out FICHERO]
"""

import argparse
import re
import sys
from collections import Counter
from pathlib import Path
from statistics import mean

from lib import refactor_log
from lib.refactor_log import LLM_CALL
from lib.run_variability import outcomes
from lib.techniques import NAMES, is_free

OTHER = "Otra"
# Cómo reconocer una técnica en la descripción libre que da el LLM
_DECLARED = [
    ("refactor_extract_method", r"extract\w*[\s-]+(\w+[\s-]+)?(method|function|helper)|helper method|decompos"),
    ("refactor_collapse_ifs_with_and",
     r"(collaps|merg|combin|consolidat)\w*\b.*\b(ifs?|conditions?|conditionals?)\b"),
    ("refactor_lambda_filter_map", r"filter\w*\W+(and\W+)?map"),
    ("refactor_lambda_reduce", r"\breduc(e|tion)\b(?!\s+(nesting|complexity|cognitive))|\bcollectors?\b|\bsum\b"),
    ("refactor_lambda_map", r"\b(streams?|lambdas?|loop|foreach)\b.*\bmap(ping)?\b|\bmap(ping)?\b.*\b(streams?|lambdas?)\b"),
    ("Guard clauses", r"guard|early (return|exit|continue)|invert\w*\b.*\b(if|condition)"),
]
_LOOP_TO_STREAM = r"\bstreams?\b|\blambdas?\b"


def declared_techniques(text: str | None) -> set[str]:
    """Técnicas que menciona la descripción del LLM: nuestras columnas `refactor_*`,
    "Guard clauses", "Streams" (sin decir cuál de los tres patrones) u OTHER."""
    text = (text or "").lower().replace("_", " ")
    found = {technique for technique, pattern in _DECLARED if re.search(pattern, text)}
    if "refactor_lambda_filter_map" in found:
        found.discard("refactor_lambda_map")
    if re.search(_LOOP_TO_STREAM, text) and not any(t.startswith("refactor_lambda") for t in found):
        found.add("Streams")
    return found or {OTHER}


def techniques_used(outcome: dict) -> set[str]:
    """Técnicas aplicadas a un método: las recomendadas (de todos los pasos) o las que declara
    el LLM."""
    if is_free(outcome["technique"]):
        return declared_techniques(outcome["decision"].get("declared_technique"))
    return set(outcome["decision"].get("techniques") or [outcome["technique"]])


def summarize(entries: list[dict], results: dict, reference: dict, cc_threshold: int) -> dict:
    """Una columna de la tabla. `results` y `reference` tienen los mismos métodos."""
    accepted = [r for r in results.values() if r["technique"]]
    calls = [e for e in refactor_log.without_dry_runs(entries) if refactor_log.event_of(e) == LLM_CALL]
    tokens = {kind: sum(int(e.get(kind) or 0) for e in calls)
              for kind in ("prompt_tokens", "completion_tokens", "tokens")}
    delta = sum(r["delta_cc"] for r in results.values())
    resolved = sum(r["final_cc"] is not None and r["final_cc"] <= cc_threshold for r in results.values())
    average = lambda key: float(mean(values)) if (
        values := [r[key] for r in results.values() if r[key] is not None]) else None
    differences = [r["delta_cc"] - reference[k]["delta_cc"] for k, r in results.items()]
    free = [r for r in accepted if is_free(r["technique"])]
    matching = [bool(techniques_used(r) & set(r["decision"].get("recommended") or ())) for r in free]
    config = refactor_log.last_run_config(entries) or {}
    # Los logs anteriores no guardan el método con más CC de cada refactor
    clean = [r["max_cc"] <= cc_threshold for r in results.values() if r["max_cc"] is not None]
    return {
        "strategy": config.get("strategy") or "recommended", "max_steps": config.get("max_steps") or 1,
        "steps": float(mean(r["decision"].get("steps") or 1 for r in accepted)) if accepted else None,
        "clean_pct": 100.0 * mean(clean) if len(clean) == len(results) else None,
        "methods": len(results),
        "candidates": float(mean(len(r["tried"]) for r in results.values())),
        "accepted": len(accepted), "accepted_pct": 100.0 * len(accepted) / len(results),
        "base_cc": average("base_cc"), "final_cc": average("final_cc"),
        "base_cyclo": average("base_cyclo"), "final_cyclo": average("final_cyclo"),
        "delta_cc": delta,
        "resolved": resolved, "resolved_pct": 100.0 * resolved / len(results),
        "better": sum(d > 0 for d in differences), "worse": sum(d < 0 for d in differences),
        "calls": len(calls), **tokens,
        "tokens_per_point": tokens["tokens"] / delta if delta > 0 and tokens["tokens"] else None,
        "techniques": Counter(t for r in accepted for t in techniques_used(r)),
        "matching_pct": 100.0 * mean(matching) if matching else None,
    }


def comparison_table(labels: list[str], logs: list[list[dict]], cc_threshold: int = 15
                     ) -> tuple[list[str], list[list]]:
    runs = [outcomes(entries) for entries in logs]
    common = set.intersection(*(set(r) for r in runs))
    if not common:
        raise ValueError("los logs no tienen ningún método en común")
    runs = [{k: r[k] for k in common} for r in runs]
    columns = [summarize(entries, r, runs[0], cc_threshold) for entries, r in zip(logs, runs)]
    rows = [
        ("strategy", "Estrategia"), ("max_steps", "Refactors por método, como máximo"), ("methods", "Métodos en común"),
        ("candidates", "Candidatos distintos por método"),
        ("accepted", "Aceptados"), ("accepted_pct", "Aceptados (%)"),
        ("steps", "Pasos aplicados por método aceptado"),
        ("base_cc", "CC media inicial"), ("final_cc", "CC media final"),
        ("base_cyclo", "Ciclomática media inicial"), ("final_cyclo", "Ciclomática media final"),
        ("delta_cc", "Σ ΔCC"),
        ("resolved", f"Con CC ≤ {cc_threshold} al final"), ("resolved_pct", f"Con CC ≤ {cc_threshold} al final (%)"),
        ("clean_pct", f"Sin ningún método con CC > {cc_threshold} al final (%)"),
        ("better", f"Métodos con más ΔCC que {labels[0]}"), ("worse", f"Métodos con menos ΔCC que {labels[0]}"),
        ("calls", "Llamadas al LLM (log entero)"), ("prompt_tokens", "Tokens de entrada (log entero)"),
        ("completion_tokens", "Tokens de salida (log entero)"), ("tokens", "Tokens totales (log entero)"),
        ("tokens_per_point", "Tokens por punto de CC reducido"),
    ]
    table = [[label, *(c[key] for c in columns)] for key, label in rows]
    used = sorted({t for c in columns for t in c["techniques"]},
                  key=lambda t: (t not in NAMES, t == OTHER, list(NAMES).index(t) if t in NAMES else 0, t))
    table += [[f"Usan {NAMES.get(t, t)}", *(c["techniques"][t] for c in columns)] for t in used]
    table.append(["Usan alguna técnica recomendada (% de aceptados)",
                  *(c["matching_pct"] if c["matching_pct"] is not None
                    else 100.0 if c["accepted"] else None for c in columns)])
    return labels, table


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Compara estrategias sobre los mismos métodos")
    parser.add_argument("logs", nargs="+", type=Path, help="Logs; el primero es la referencia")
    parser.add_argument("--labels", nargs="+", help="Nombre de cada log (def: el del fichero)")
    parser.add_argument("--cc-threshold", type=int, default=15)
    parser.add_argument("--format", choices=("text", "csv", "latex"), default="text")
    parser.add_argument("--out", type=Path, help="Fichero de salida (def: salida estándar)")
    args = parser.parse_args(argv)
    labels = args.labels or [p.stem.removeprefix("refactor_log_") for p in args.logs]
    if len(args.logs) < 2 or len(labels) != len(args.logs):
        parser.error("hacen falta dos logs o más y, con --labels, un nombre para cada uno")
    logs = [refactor_log.read_log(p) for p in args.logs]
    try:
        table = comparison_table(labels, logs, args.cc_threshold)
    except ValueError as e:
        parser.error(str(e))
    if len({frozenset(outcomes(entries)) for entries in logs}) > 1:
        print("[AVISO] Los logs no tienen los mismos métodos: el coste de cada uno incluye métodos que "
              "no se comparan. Usa la misma --methods-file en todas las ejecuciones.", file=sys.stderr)
    refactor_log.write_output(refactor_log.render_table(*table, args.format), args.out)


if __name__ == "__main__":
    main()
