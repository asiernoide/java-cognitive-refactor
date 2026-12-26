"""
Esquema y lectura del log del bucle de refactorización (`refactor_log*.jsonl`).

Cada línea del log es un objeto JSON con un campo `event` que dice qué es
(esquema v2, ver docs/log-schema.md):

    run_config  cabecera de cada ejecución (λ, modelo, semilla, modo, commit...)
    llm_call    una llamada al LLM (tokens o error)
    candidate   un candidato generado por el LLM para una pareja método-técnica,
                válido (con sus métricas y su score) o no (con el motivo)
    filter      candidatos descartados por el límite opcional de ciclomática
    decision    resultado final de un método (`status`: kept, keep_original...)
    tests       tiempos de la suite del proyecto antes y después del pase

Los logs anteriores (v1, sin `event` ni `schema_version`) se clasifican por sus
campos: así este módulo resume con las mismas reglas los logs nuevos y los ya
existentes. En v1 la decisión `kept` repetía `technique` y `candidate_cc` del
candidato elegido, de modo que contar las líneas con `candidate_cc` sumaba los
candidatos y las decisiones `kept`.

Uso:
    python -m lib.refactor_log LOG [LOG ...] [--labels A B ...]
                               [--cc-threshold 15] [--format text|csv|latex]
                               [--out FICHERO]
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter
from pathlib import Path

SCHEMA_VERSION = 2

RUN_CONFIG = "run_config"
LLM_CALL = "llm_call"
CANDIDATE = "candidate"
FILTER = "filter"
DECISION = "decision"
TESTS = "tests"
EVENTS = (RUN_CONFIG, LLM_CALL, CANDIDATE, FILTER, DECISION, TESTS)

ACCEPTED = "kept"
ACCEPTED_DRY_RUN = "kept_dry_run"  # se habría aplicado, pero era un --dry-run
# Estados finales de un método, en el orden en que se muestran en el resumen.
STATUSES = ("kept", "keep_original", "no_valid_candidate", "apply_failed",
            "llm_error", "not_found", "no_technique", "no_file", ACCEPTED_DRY_RUN)

# Eventos v1 que eran llamadas al LLM: "llm_batch" (llamada inicial de un lote
# con sus tokens) y "batch" (error de una llamada de lote).
_LEGACY_LLM_EVENTS = {"llm_batch": True, "batch": False}


# ---------------------------------------------------------------------------
# Ficheros de cada ejecución
# ---------------------------------------------------------------------------

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_WORKER_SUFFIX = re.compile(r"(^|_)w\d+$")  # reservado para los logs de run_parallel


def check_run_id(run_id: str) -> str:
    """Valida un --run-id: se usa como nombre de fichero y de carpeta."""
    if not _RUN_ID.fullmatch(run_id) or _WORKER_SUFFIX.search(run_id):
        raise ValueError(f"run-id no válido: {run_id!r} (letras, números, '.', '_' y '-'; "
                         f"no puede acabar en w<número>, que son los logs de los workers)")
    return run_id


def log_path(data_dir: Path, run_id: str | None = None) -> Path:
    """Log de una ejecución: refactor_log.jsonl o refactor_log_<run-id>.jsonl."""
    return Path(data_dir) / (f"refactor_log_{run_id}.jsonl" if run_id else "refactor_log.jsonl")


def worker_log_path(main_log: Path, index: int) -> Path:
    return main_log.with_name(f"{main_log.stem}_w{index}.jsonl")


def worker_logs(main_log: Path) -> list[Path]:
    """Logs parciales de los workers de `main_log`, sin los de otras ejecuciones."""
    return sorted(main_log.parent.glob(f"{main_log.stem}_w[0-9]*.jsonl"))


def forget(path: Path, projects: set[str] | None = None) -> None:
    """Borra del log lo registrado sobre unos proyectos (None = el log entero)."""
    if not path.exists():
        return
    if projects is None:
        path.unlink()
        return
    kept = [e for e in read_log(path) if e.get("project") not in projects]
    path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in kept),
                    encoding="utf-8")


# ---------------------------------------------------------------------------
# Configuración con la que se generó un log
# ---------------------------------------------------------------------------

# Parámetros que cambian el resultado: dos ejecuciones con valores distintos no se
# pueden mezclar en un mismo log.
RESULT_SETTINGS = {"cyclo_penalty": "λ", "max_cyclo_delta_pct": "límite de ciclomática (%)",
                   "seed": "semilla", "strategy": "estrategia",
                   "max_steps": "pasos", "mode": "modo", "model": "modelo",
                   "temperature": "temperatura", "reasoning_effort": "reasoning_effort"}


def last_run_config(entries: list[dict]) -> dict | None:
    """Cabecera de la última ejecución real (los dry-run no dejan resultados)."""
    configs = [e for e in entries if event_of(e) == RUN_CONFIG and not is_dry_run(e)]
    return configs[-1] if configs else None


def config_differences(previous: dict, current: dict) -> list[str]:
    """Parámetros que cambian el resultado y no coinciden, listos para mostrar. No cuentan
    los que la cabecera anterior no guardaba."""
    return [f"{label}: {previous.get(key)} en el log, {current.get(key)} ahora"
            for key, label in RESULT_SETTINGS.items()
            if key in previous and previous[key] != current.get(key)]


# ---------------------------------------------------------------------------
# Lectura y clasificación
# ---------------------------------------------------------------------------

def read_log(path: Path) -> list[dict]:
    """Entradas del log en orden; ignora las líneas vacías o que no son JSON."""
    entries = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


def event_of(entry: dict) -> str:
    """Tipo de una entrada, tanto en el esquema v2 como en los logs v1."""
    event = entry.get("event")
    if event in EVENTS:
        return event
    if event in _LEGACY_LLM_EVENTS:
        return LLM_CALL
    if event is not None:
        return str(event)
    if "status" in entry:
        return DECISION
    if "candidate_cc" in entry or "valid" in entry:
        return CANDIDATE
    return FILTER  # v1: aviso del límite de ciclomática, sin estado ni candidato


def is_dry_run(entry: dict) -> bool:
    """True si la entrada es de un --dry-run: no cambió nada en la copia de trabajo.

    Los logs anteriores solo lo indicaban en `decision`, con el estado `kept`.
    """
    return bool(entry.get("dry_run")) or entry.get("decision") == "kept(dry-run)"


def without_dry_runs(entries: list[dict]) -> list[dict]:
    """Entradas de las ejecuciones reales; las de los dry-run no son resultados.

    Si el log solo contiene dry-run se devuelve entero, para poder consultarlo.
    """
    real = [e for e in entries if not is_dry_run(e)]
    return real if any(event_of(e) == DECISION for e in real) else entries


def llm_call_ok(entry: dict) -> bool:
    """True si la llamada al LLM devolvió respuesta (v2: `ok`; v1: tipo de evento)."""
    if "ok" in entry:
        return bool(entry["ok"])
    return _LEGACY_LLM_EVENTS.get(entry.get("event"), "reason" not in entry)


def method_key(entry: dict) -> tuple[str, str, int] | None:
    """Identidad de un método en el log: (proyecto, fichero, línea de inicio original)."""
    if entry.get("start_line") is None or "project" not in entry or "file" not in entry:
        return None
    return entry["project"], entry["file"], int(entry["start_line"])


def chosen_metric(decision: dict, metric: str):
    """Métrica del candidato aplicado en una decisión `kept` (`cc`, `cyclo`, `loc`...).

    En v2 la decisión la guarda como `chosen_<métrica>`; en v1, como `candidate_<métrica>`.
    """
    value = decision.get(f"chosen_{metric}")
    return decision.get(f"candidate_{metric}") if value is None else value


def schema_versions(entries: list[dict]) -> set[int]:
    """Versiones de esquema presentes (1 = entradas sin `schema_version`)."""
    return {int(e.get("schema_version", 1)) for e in entries}


def final_decisions(entries: list[dict]) -> dict[tuple[str, str, int], dict]:
    """Última decisión de cada método (al reanudar, un método puede tener varias)."""
    final = {}
    for e in entries:
        key = method_key(e)
        if key is not None and event_of(e) == DECISION:
            final[key] = e
    return final


def valid_candidates(entries: list[dict]) -> list[dict]:
    return [e for e in entries if event_of(e) == CANDIDATE and e.get("valid") is True]


def _candidate_fingerprint(e: dict) -> tuple:
    """Huella de un candidato concreto: misma salida medida en el mismo instante."""
    return (e.get("project"), e.get("file"), e.get("start_line"), e.get("technique"),
            e.get("candidate_cc"), e.get("candidate_cyclo"), e.get("candidate_loc"),
            e.get("timestamp"))


# ---------------------------------------------------------------------------
# Resumen
# ---------------------------------------------------------------------------

def summarize(entries: list[dict], cc_threshold: int = 15,
              reference: list[dict] | None = None) -> dict:
    """Recuentos sin ambigüedad de un log.

    Los candidatos se cuentan por eventos `candidate` (nunca por la presencia de
    `candidate_cc`) y los métodos por su última decisión. Con `reference` se
    cuenta además cuántos candidatos válidos son idénticos (misma salida y
    timestamp) a los de otro log, lo que delata logs derivados de otra ejecución.
    Las entradas de un dry-run no cuentan si el log tiene además ejecuciones reales.
    """
    entries = without_dry_runs(entries)
    events = Counter(event_of(e) for e in entries)
    valid = valid_candidates(entries)
    pairs = {(e.get("project"), e.get("file"), e.get("start_line"), e.get("step"), e.get("technique"))
             for e in valid}
    llm = [e for e in entries if event_of(e) == LLM_CALL]
    final = final_decisions(entries)
    statuses = Counter(d.get("status") for d in final.values())
    accepted = [d for d in final.values() if d.get("status") == ACCEPTED]
    accepted_cc = [(int(d["base_cc"]), int(chosen_metric(d, "cc"))) for d in accepted
                   if d.get("base_cc") is not None and chosen_metric(d, "cc") is not None]
    accepted_cyclo = [(int(d["base_cyclo"]), int(chosen_metric(d, "cyclo"))) for d in accepted
                      if d.get("base_cyclo") is not None and chosen_metric(d, "cyclo") is not None]
    below = sum(1 for _base, cc in accepted_cc if cc <= cc_threshold)

    runs = [e for e in entries if event_of(e) == RUN_CONFIG]
    summary = {
        "schema_versions": "+".join(f"v{v}" for v in sorted(schema_versions(entries))) or None,
        "runs": len(runs),
        "cyclo_penalties": sorted({float(e["cyclo_penalty"]) for e in runs
                                   if e.get("cyclo_penalty") is not None}) or None,
        "entries": len(entries),
        "rows_with_candidate_cc": sum(1 for e in entries if "candidate_cc" in e),
        "valid_candidate_rows": len(valid),
        "valid_candidate_pairs": len(pairs),
        "repeated_candidate_rows": len(valid) - len(pairs),
        "invalid_candidate_rows": sum(1 for e in entries
                                      if event_of(e) == CANDIDATE and e.get("valid") is not True),
        "llm_calls": len(llm),
        "llm_calls_failed": sum(1 for e in llm if not llm_call_ok(e)),
        "llm_calls_without_tokens": sum(1 for e in llm if llm_call_ok(e) and not e.get("tokens")),
        "llm_tokens": sum(int(e.get("tokens") or 0) for e in llm),
        **{f"llm_{kind}": sum(int(e[kind]) for e in llm if e.get(kind) is not None)
           if any(e.get(kind) is not None for e in llm) else None
           for kind in ("prompt_tokens", "completion_tokens")},
        "decision_rows": events[DECISION],
        "methods": len(final),
        **{f"status_{s}": statuses.get(s, 0) for s in STATUSES},
        "accepted_cc_le_threshold": below,
        "accepted_cc_le_threshold_pct": (100.0 * below / len(accepted_cc)) if accepted_cc else None,
        "accepted_delta_cc": sum(base - cc for base, cc in accepted_cc),
        "accepted_delta_cyclo": sum(cyclo - base for base, cyclo in accepted_cyclo),
        "cc_threshold": cc_threshold,
    }
    other = sorted(set(statuses) - set(STATUSES), key=str)
    for s in other:
        summary[f"status_{s}"] = statuses[s]
    if reference is not None:
        ref = {_candidate_fingerprint(e) for e in valid_candidates(reference)}
        summary["valid_candidates_shared_with_reference"] = sum(
            1 for e in valid if _candidate_fingerprint(e) in ref)
    return summary


# Filas del informe: (clave del resumen, etiqueta)
REPORT_ROWS = [
    ("schema_versions", "Versión del esquema"),
    ("runs", "Ejecuciones (cabeceras run_config)"),
    ("cyclo_penalties", "λ de las ejecuciones (run_config)"),
    ("entries", "Entradas del log"),
    ("rows_with_candidate_cc", "Filas con candidate_cc (en v1: candidatos + decisiones kept)"),
    ("valid_candidate_rows", "Candidatos válidos (filas)"),
    ("valid_candidate_pairs", "Candidatos válidos únicos (método, técnica)"),
    ("repeated_candidate_rows", "Filas de candidato repetidas"),
    ("valid_candidates_shared_with_reference", "Candidatos válidos idénticos a los del primer log"),
    ("invalid_candidate_rows", "Candidatos no válidos"),
    ("llm_calls", "Llamadas al LLM registradas"),
    ("llm_calls_failed", "Llamadas al LLM fallidas"),
    ("llm_calls_without_tokens", "Llamadas correctas sin datos de tokens"),
    ("llm_tokens", "Tokens de las llamadas registradas"),
    ("llm_prompt_tokens", "  de entrada"),
    ("llm_completion_tokens", "  de salida"),
    ("decision_rows", "Decisiones (filas)"),
    ("methods", "Métodos con decisión"),
    *[(f"status_{s}", f"Estado final: {s}") for s in STATUSES],
    ("accepted_cc_le_threshold", "Aceptados con CC ≤ umbral"),
    ("accepted_cc_le_threshold_pct", "Aceptados con CC ≤ umbral (% de aceptados)"),
    ("accepted_delta_cc", "Σ ΔCC de los aceptados (base − final)"),
    ("accepted_delta_cyclo", "Σ ΔCyclo de los aceptados (final − base)"),
]


def _format(value, decimal: str) -> str:
    if value is None:
        return "—"
    if isinstance(value, str):
        return value
    if isinstance(value, list):  # λ de las cabeceras: tal cual, sin redondear
        return " / ".join(f"{v:g}".replace(".", decimal) for v in value)
    if isinstance(value, float):
        return f"{value:.1f}".replace(".", decimal)
    return str(value)


def report_rows(summaries: list[dict]) -> list[list]:
    """Filas del informe: etiqueta y el valor (sin formatear) de cada log."""
    keys = set().union(*summaries) if summaries else set()
    threshold = summaries[0]["cc_threshold"] if summaries else 15
    rows = []
    for key, label in REPORT_ROWS:
        if key not in keys:
            continue
        rows.append([label.replace("umbral", str(threshold))] + [s.get(key) for s in summaries])
    return rows


def _tex(cell: str) -> str:
    for plain, escaped in (("_", r"\_"), ("%", r"\%"), ("Σ", r"$\Sigma$"), ("Δ", r"$\Delta$"),
                           ("≤", r"$\leq$"), ("λ", r"$\lambda$"), ("·", r"$\cdot$")):
        cell = cell.replace(plain, escaped)
    return cell


def render_table(columns: list[str], rows: list[list], fmt: str = "text") -> str:
    """Tabla de métricas (una fila por métrica, una columna por log o por λ).

    `rows` = [etiqueta, valor, valor, ...]; los valores se formatean aquí: enteros tal
    cual, reales con un decimal (coma decimal en LaTeX) y None como «—».
    """
    if fmt == "csv":
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["métrica", *columns])
        writer.writerows([[r[0]] + [_format(v, ".") for v in r[1:]] for r in rows])
        return out.getvalue()
    if fmt == "latex":
        table = [["Métrica", *columns]] + [[r[0]] + [_format(v, "{,}") for v in r[1:]]
                                           for r in rows]
        lines = [r"\begin{tabular}{l" + "r" * len(columns) + "}", r"\toprule",
                 " & ".join(map(_tex, table[0])) + r" \\", r"\midrule"]
        lines += [" & ".join(map(_tex, r)) + r" \\" for r in table[1:]]
        lines += [r"\bottomrule", r"\end{tabular}"]
        return "\n".join(lines) + "\n"
    table = [["", *columns]] + [[r[0]] + [_format(v, ".") for v in r[1:]] for r in rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(table[0]))]
    return "\n".join(
        "  ".join(cell.ljust(widths[0]) if i == 0 else cell.rjust(widths[i])
                  for i, cell in enumerate(r)) for r in table) + "\n"


def render(labels: list[str], summaries: list[dict], fmt: str = "text") -> str:
    return render_table(labels, report_rows(summaries), fmt)


def write_output(text: str, out: Path | None) -> None:
    """Escribe en `out` o en la salida estándar (en UTF-8 también en Windows)."""
    if out:
        out.write_text(text, encoding="utf-8")
        return
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(text)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Recuentos de uno o varios logs del bucle de refactorización")
    parser.add_argument("logs", nargs="+", type=Path, help="Ficheros refactor_log*.jsonl")
    parser.add_argument("--labels", nargs="+", help="Nombre de cada columna (def: nombre del fichero)")
    parser.add_argument("--cc-threshold", type=int, default=15,
                        help="Umbral de CC para contar los métodos que quedan resueltos (def. 15)")
    parser.add_argument("--format", choices=("text", "csv", "latex"), default="text")
    parser.add_argument("--out", type=Path, help="Fichero de salida (def: salida estándar)")
    args = parser.parse_args(argv)

    labels = args.labels or [p.stem for p in args.logs]
    if len(labels) != len(args.logs):
        parser.error("--labels debe tener un nombre por log")
    logs = [read_log(p) for p in args.logs]
    reference = logs[0] if len(logs) > 1 else None
    summaries = [summarize(entries, args.cc_threshold, reference) for entries in logs]
    write_output(render(labels, summaries, args.format), args.out)


if __name__ == "__main__":
    main()
