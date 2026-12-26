"""
Bucle de refactorización con LLM.

Lee el dataset clasificado (analysis/output/aggregated_method_data_metrics_labels.csv,
columnas refactor_* = 1) y, para cada método, genera candidatos y elige el mejor
por el score S = ΔCC − λ·max(0, ΔCyclo); aplica y commitea solo si S > 0. Trabaja
sobre copias (out/), sin tocar projects/. La CC/Ciclomática del candidato es el TOTAL
del código que añade (método principal + métodos nuevos), con cualquier técnica.

REFACTOR_MODE=stream: una llamada por técnica; batch: varios métodos en UNA
llamada con reintentos dirigidos de los fallidos (error exacto como feedback) y
streaming con guardia de reloj.

Log: una línea JSON por evento (run_config, llm_call, candidate, filter, decision,
tests); el esquema está en docs/log-schema.md y `python -m lib.refactor_log LOG`
resume un log sin contar dos veces los candidatos.

Config (.env):
    WORK_DIR, CC_THRESHOLD, REFACTOR_CYCLO_PENALTY (λ),
    REFACTOR_MAX_CYCLO_DELTA_PCT, REFACTOR_SEED, REFACTOR_MAX_TOKENS,
    REFACTOR_MODE, REFACTOR_BATCH_MAX_TOKENS, REFACTOR_BATCH_TIMEOUT,
    REFACTOR_BATCH_RETRIES, REFACTOR_RUN_TESTS, SHOW_TERMINAL, LLM_* (ver README)

Uso:
    python refactor_loop.py [--project X] [--limit N] [--dry-run]
                           [--run-id ID] [--fresh] [--log F] [--resume F]
                           [--force-resume] [--quiet]
    python run_parallel.py -n 4 [--run-id ID] [--fresh] [--resume F]
"""

import argparse
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

from lib import ast_analyzer as ast
from lib import candidates as cand
from lib import llm_client, progress_monitor, refactor_log, scoring, workspace
from lib.refactor_log import CANDIDATE, DECISION, FILTER, LLM_CALL, RUN_CONFIG, TESTS

load_dotenv()

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
PROJECTS_DIR = os.getenv("PROJECTS_DIR", "projects")
WORK_DIR = os.getenv("WORK_DIR", "out")
CC_THRESHOLD = int(os.getenv("CC_THRESHOLD", "15"))
CYCLO_PENALTY = float(os.getenv("REFACTOR_CYCLO_PENALTY", "1"))
MAX_CYCLO_DELTA_PCT = float(os.getenv("REFACTOR_MAX_CYCLO_DELTA_PCT", "0"))
SEED = int(os.getenv("REFACTOR_SEED", "42"))
REFACTOR_MAX_TOKENS = int(os.getenv("REFACTOR_MAX_TOKENS", "24000"))
RUN_TESTS = os.getenv("REFACTOR_RUN_TESTS", "never")
REFACTOR_MODE = os.getenv("REFACTOR_MODE", "stream")  # stream | batch
REFACTOR_BATCH_MAX_TOKENS = int(os.getenv("REFACTOR_BATCH_MAX_TOKENS", "100000"))
REFACTOR_BATCH_TIMEOUT = int(os.getenv("REFACTOR_BATCH_TIMEOUT", "600"))  # guardia mínima, adaptativa
REFACTOR_BATCH_RETRIES = int(os.getenv("REFACTOR_BATCH_RETRIES", "2"))
# Deadline para una generación individual en modo stream (una técnica), por si el
# método es grande. El corte por stream silencioso lo aplica LLM_STALL_TIMEOUT.
REFACTOR_STREAM_TIMEOUT = int(os.getenv("REFACTOR_STREAM_TIMEOUT", "1800"))
# Último recurso: reintentar en modo stream (una llamada por método/técnica) los
# métodos que agotan los reintentos de batch.
REFACTOR_STREAM_FALLBACK = os.getenv("REFACTOR_STREAM_FALLBACK", "1").strip().lower() \
    in ("1", "true", "yes", "on")
# Límites por llamada batch: nº de métodos y tokens de SALIDA estimados. Si se
# superan, el JSON del modelo se trunca (respuesta vacía/incompleta), así que el
# lote se trocea antes de llamar.
REFACTOR_BATCH_MAX_METHODS = int(os.getenv("REFACTOR_BATCH_MAX_METHODS", "3"))
REFACTOR_BATCH_OUTPUT_BUDGET = int(os.getenv("REFACTOR_BATCH_OUTPUT_BUDGET", "6000"))

TARGETS = [
    "refactor_extract_method",
    "refactor_collapse_ifs_with_and",
    "refactor_lambda_map",
    "refactor_lambda_filter_map",
    "refactor_lambda_reduce",
]

# Estados terminales que NO se reintentan al reanudar; el resto (llm_error,
# not_found, no_valid_candidate, apply_failed) sí se reintenta.
SETTLED_STATUSES = {"kept", "keep_original", "no_technique", "no_file"}

TECHNIQUE_DESC = {
    "refactor_extract_method": (
        "Extract Method: extract cohesive blocks of the method body into new private "
        "method(s) and call them from the original method. Return the refactored original "
        "method and the new method(s)."
    ),
    "refactor_collapse_ifs_with_and": (
        "Collapse nested if statements into a single condition using && when it is "
        "semantically equivalent (the collapsed inner if must not have an else)."
    ),
    "refactor_lambda_map": (
        "Replace a foreach loop that transforms each element into a new collection with "
        "stream().map(...).collect(...)."
    ),
    "refactor_lambda_filter_map": (
        "Replace a foreach loop with a single if guard and a simple operation inside with "
        "stream().filter(...).map(...).collect(...)."
    ),
    "refactor_lambda_reduce": (
        "Replace a foreach loop that accumulates a single result (sum, count, "
        "concatenation, max/min) with stream().reduce(...) or stream().collect(...)."
    ),
}

SYSTEM_PROMPT = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. Respond ONLY with the refactored method's Java source code: no markdown "
    "fences, no explanations, no commentary. Preserve the exact method signature and the "
    "behavior of the original code. Return a single method declaration."
)

SYSTEM_PROMPT_JSON = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. Respond ONLY with a JSON object with exactly two fields: "
    "\"main_method\" (the refactored original method as a single Java method declaration, "
    "with the exact same signature) and \"new_methods\" (an array of new private Java "
    "method declarations). No other text, no markdown."
)

SYSTEM_PROMPT_BATCH = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. You receive a JSON object with an array of Java methods to refactor. "
    "Respond ONLY with a JSON object with a single field \"refactors\": an array of "
    "entries. For EVERY method id, provide ONE entry for EACH technique in its "
    "\"techniques\" array (e.g. if a method lists 2 techniques, output 2 entries for it). "
    "Each entry must be a JSON object with exactly: \"id\" (the input method id, an "
    "integer), \"technique\" (one of the allowed techniques for that method), "
    "\"main_method\" (the refactored original method as a single Java method declaration "
    "with the exact same signature as the input), and \"new_methods\" (an array of new "
    "private Java method declarations; an empty array when the technique is not Extract "
    "Method). Preserve the behavior of every method exactly. No text outside the JSON."
)

SYSTEM_PROMPT_BATCH_RETRY = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. You receive a JSON object with an array of Java methods that FAILED in "
    "a previous refactoring attempt. Each method includes an \"errors\" object that maps "
    "each technique to retry to the exact error (typically a Java parser/compile error) "
    "that the previous attempt with that technique produced. Respond ONLY with a JSON "
    "object with a single field \"refactors\": an array of entries. For EVERY method id, "
    "provide ONE entry for EACH technique in its \"techniques\" array. Each "
    "entry must be a JSON object with exactly: \"id\" (the input method id, an integer), "
    "\"technique\" (one of the allowed techniques for that method), \"main_method\" (the "
    "refactored original method as a single Java method declaration with the exact same "
    "signature as the input), and \"new_methods\" (an array of new private Java method "
    "declarations; an empty array when the technique is not Extract Method). FIX the "
    "errors shown in each method's \"errors\" field: the result MUST be syntactically "
    "valid Java that parses. Preserve behavior exactly. No text outside the JSON."
)

RNG = random.Random(SEED)
LOG_PATH = refactor_log.log_path(DATA_DIR)
DRY_RUN = False  # --dry-run: las entradas del log se marcan y no cuentan al reanudar
# Dataset clasificado (main.py -> aggregate_method_data.py -> metrics_classifier.py):
# es la fuente del bucle; incluye la columna `project` y las técnicas `refactor_*`.
CLASSIFIED_DATASET = (
    Path(__file__).resolve().parent / "analysis" / "output"
    / "aggregated_method_data_metrics_labels.csv"
)


# ---------------------------------------------------------------------------
# Progreso en vivo y reanudación
# ---------------------------------------------------------------------------

def fmt_eta(seconds: float) -> str:
    s = int(seconds)
    return "%dh%02dm" % (s // 3600, (s % 3600) // 60)


class Progress:
    """Progreso en vivo: línea \\r + checkpoint cada N métodos."""

    def __init__(self, total: int, labeled_total: int, checkpoint_every: int = 25,
                 quiet: bool = False):
        self.total = total
        self.labeled_total = labeled_total
        self.checkpoint_every = checkpoint_every
        self.quiet = quiet
        self.processed = 0
        self.labeled_done = 0
        self.resume_skipped = 0
        self.counts = {}
        self.t0 = time.time()
        self._last = 0.0

    def update(self, status: str, labeled: bool = False, resumed: bool = False):
        self.processed += 1
        if resumed:
            # los reanudados se cuentan una sola vez (via resume_skipped)
            self.resume_skipped += 1
        else:
            self.counts[status] = self.counts.get(status, 0) + 1
            if labeled:
                self.labeled_done += 1
        self._render_live()
        if self.processed % self.checkpoint_every == 0:
            self._render_checkpoint()

    def _counts_str(self) -> str:
        parts = ["%s=%d" % (k, v) for k, v in sorted(self.counts.items())]
        if self.resume_skipped:
            parts.append("reanudados=%d" % self.resume_skipped)
        return " ".join(parts)

    def _rate(self):
        elapsed = time.time() - self.t0
        return self.processed / elapsed if elapsed > 0 else 0.0, elapsed

    def _eta(self):
        """ETA por el ritmo de métodos etiquetados (los rápidos van a ~60/s)."""
        elapsed = time.time() - self.t0
        if self.labeled_done <= 0 or elapsed <= 0:
            return "?"
        labeled_rate = self.labeled_done / elapsed
        remaining_labeled = max(0, self.labeled_total - self.labeled_done)
        remaining_total = max(0, self.total - self.processed)
        remaining_fast = max(0, remaining_total - remaining_labeled)
        eta_labeled = remaining_labeled / labeled_rate if labeled_rate > 0 else 0.0
        eta_fast = remaining_fast / 60.0 if remaining_fast > 0 else 0.0
        return fmt_eta(eta_labeled + eta_fast)

    def _render_live(self):
        if self.quiet:
            return
        now = time.time()
        if now - self._last < 2:
            return
        self._last = now
        rate, elapsed = self._rate()
        print("\r[%s] %d/%d métodos (%d con técnica) | ETA %s | %s     " % (
            fmt_eta(elapsed), self.processed, self.total, self.labeled_done,
            self._eta(), self._counts_str()), end="", flush=True)

    def _render_checkpoint(self):
        _, elapsed = self._rate()
        print("\n[CHECKPOINT] %d/%d métodos (%d con técnica) | transcurrido %s | ETA %s | %s"
              % (self.processed, self.total, self.labeled_done, fmt_eta(elapsed),
                 self._eta(), self._counts_str()), flush=True)

    def finish(self):
        print("\n--- Fin del bucle ---")
        print(self._counts_str(), flush=True)


def load_done_keys(resume_path: Path | None = None) -> set[tuple[str, str, int]]:
    """Métodos ya procesados (project, file, start_line) para reanudar sin repetir."""
    path = resume_path or LOG_PATH
    keys = set()
    if not path.exists():
        return keys
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            # Solo los estados "asentados" cuentan como hechos; los fallos
            # (llm_error, not_found, no_valid_candidate, apply_failed) se reintentan.
            # Un dry-run no deja nada hecho.
            if refactor_log.is_dry_run(e):
                continue
            if e.get("status") in SETTLED_STATUSES and e.get("start_line") is not None:
                keys.add((e["project"], e["file"], int(e["start_line"])))
    return keys


# ---------------------------------------------------------------------------
# Utilidades de fichero / código
# ---------------------------------------------------------------------------

def read_lines(path: Path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().splitlines(keepends=True)


def write_lines(path: Path, lines):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("".join(lines))


def file_eol(path: Path) -> str:
    with open(path, "rb") as f:
        head = f.read(4096)
    return "\r\n" if b"\r\n" in head else "\n"


def clean_code(content: str) -> str:
    """Quita los fences de Markdown que envuelven el código. No toca el código: si viene
    incompleto, lo rechazará el parser."""
    code = content.strip()
    if code.startswith("```"):
        code = code.split("```", 2)[1] if code.count("```") >= 2 else code[3:]
    code = code.strip()
    # Quitar líneas sueltas de fence (p.ej. "java") que algunos modelos dejan
    lines = code.split("\n")
    while lines and (not lines[0].strip() or lines[0].strip().lower() == "java"):
        lines.pop(0)
    return "\n".join(lines).strip()


def reindent(code: str, base_indent: str) -> list[str]:
    """Normaliza la indentación del bloque devuelto por el LLM usando como
    referencia relativa la indentación de la primera línea no vacía (la firma
    del método), y la re-posiciona a la indentación base del método original."""
    raw = code.strip("\n")
    lines = raw.split("\n")
    first = next((i for i, l in enumerate(lines) if l.strip()), 0)
    decl_indent = len(lines[first]) - len(lines[first].lstrip())
    out = []
    for l in lines:
        if l.strip():
            rel = max(0, (len(l) - len(l.lstrip())) - decl_indent)
            out.append(base_indent + " " * rel + l.strip())
        else:
            out.append("")
    return out


def apply_candidate(full_path: Path, base: dict, main_code: str, new_methods: list[str]) -> bool:
    """Reemplaza el método original por main_code e inserta new_methods (si hay)
    justo después del método, dentro de la clase. Devuelve True si se aplicó."""
    start, end = base["method_start_line"], base["method_end_line"]
    lines = read_lines(full_path)
    if start < 1 or end > len(lines):
        return False
    eol = file_eol(full_path)
    base_indent = re.match(r"^[ \t]*", lines[start - 1]).group(0)
    block = reindent(main_code, base_indent)

    replacement = [l + eol for l in block]
    for nm in new_methods or []:
        nm_block = reindent(nm, base_indent)
        replacement.append(eol)  # línea en blanco separadora
        replacement.extend(l + eol for l in nm_block)

    lines[start - 1:end] = replacement
    write_lines(full_path, lines)
    return True


# ---------------------------------------------------------------------------
# LLM y candidatos
# ---------------------------------------------------------------------------

def extract_source(full_path: Path, base: dict) -> str:
    lines = read_lines(full_path)
    start, end = base["method_start_line"], base["method_end_line"]
    return "".join(lines[start - 1:end])


def looks_like_java_method(code: str) -> bool:
    """Guard: rechaza salidas vacías o que no parecen un método Java."""
    stripped = (code or "").strip()
    return len(stripped) >= 20 and "(" in stripped and "{" in stripped


def request_refactor(client, technique: str, signature: str, source: str):
    """Pide al LLM el refactor de un método y devuelve (main_code, new_methods, usage).

    Extract Method usa el contrato JSON (main_method + new_methods); el resto de
    técnicas devuelven solo el código Java del método.
    """
    if technique == "refactor_extract_method":
        user = (
            f"Refactor this method to reduce its cognitive complexity using the technique: "
            f"{TECHNIQUE_DESC[technique]}. Keep the exact signature `{signature}` for "
            "main_method. Do not change behavior.\n\n```java\n" + source + "\n```"
        )
        data, usage = client.chat_json([
            {"role": "system", "content": SYSTEM_PROMPT_JSON},
            {"role": "user", "content": user},
        ], max_tokens=REFACTOR_MAX_TOKENS, timeout=REFACTOR_STREAM_TIMEOUT, stream=True)
        return data.get("main_method", ""), data.get("new_methods") or [], usage

    user = (
        f"Refactor this method to reduce its cognitive complexity using the technique: "
        f"{TECHNIQUE_DESC[technique]}. Keep the exact signature `{signature}`. "
        "Do not change behavior. Return only the Java code.\n\n```java\n" + source + "\n```"
    )
    content, usage = client.chat([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ], max_tokens=REFACTOR_MAX_TOKENS, timeout=REFACTOR_STREAM_TIMEOUT, stream=True)
    return clean_code(content), [], usage


def token_usage(usage: dict | None) -> dict:
    """Tokens de una llamada tal como los informa el proveedor (None = no los informa)."""
    usage = usage or {}
    return {"prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "tokens": usage.get("total_tokens")}


def try_technique(client, project: str, work_path: Path, rel_file: str, start_line: int,
                  base: dict, technique: str, origin: str = "stream") -> dict | None:
    """Aplica una técnica (LLM → aplicar → medir → deshacer) y devuelve el candidato."""
    signature = base["method_signature"]
    where = dict(project=project, file=rel_file, start_line=start_line,
                 signature=signature, technique=technique)
    current = locate_in_copy(work_path / rel_file, cand.method_id(base))
    if current is None:
        log_rejected_candidate(**where, origin=origin,
                               reason="no se encuentra el método en la copia de trabajo")
        return None
    source = extract_source(work_path / rel_file, current)

    try:
        main_code, new_methods, usage = request_refactor(client, technique, signature, source)
    except llm_client.LLMError as e:
        log_entry(LLM_CALL, **where, mode="stream", ok=False, reason=f"LLM error: {e}",
                  **token_usage(e.usage))
        return None
    used = token_usage(usage)
    log_entry(LLM_CALL, **where, mode="stream", ok=True, **used)

    if not looks_like_java_method(main_code):
        log_rejected_candidate(**where, origin=origin,
                               reason="salida del LLM vacía o demasiado corta")
        return None

    candidate, _reason = evaluate_candidate(work_path, rel_file, base, technique,
                                            main_code, new_methods, project, origin=origin,
                                            tokens=used["tokens"], start_line=start_line)
    return candidate


def locate_in_copy(full_path: Path, target: tuple[str, str]) -> dict | None:
    """Métricas y líneas ACTUALES del método en la copia (None si no se encuentra).

    Las líneas medidas al preparar el método pueden haber quedado viejas: otro método
    del mismo fichero puede haberse refactorizado entre medias.
    """
    try:
        return cand.find_method(ast.analyze_all_methods(str(full_path)), target)
    except ast.AnalyzerError as e:
        print(f"  [WARN] {full_path}: {e}", file=sys.stderr)
        return None


def evaluate_candidate(work_path: Path, rel_file: str, base: dict,
                       technique: str, main_code: str, new_methods: list,
                       project: str, origin: str, tokens: int | None = None,
                       start_line: int | None = None) -> tuple[dict | None, str | None]:
    """Aplica → mide → revierte. Devuelve (candidato, None) o (None, motivo del rechazo).

    La CC y la ciclomática del candidato son el TOTAL del código que añade: el método
    principal más todos los métodos nuevos, con cualquier técnica. Así, mover la
    complejidad a otro método no cuenta como reducirla. `tokens` solo se indica cuando la
    llamada generó este candidato y nada más.
    """
    full_path = work_path / rel_file
    target = cand.method_id(base)

    def reject(reason: str) -> tuple[None, str]:
        log_rejected_candidate(project=project, file=rel_file, start_line=start_line,
                               signature=base["method_signature"], technique=technique,
                               origin=origin, reason=reason)
        return None, reason

    current = locate_in_copy(full_path, target)
    if current is None:
        return reject("no se encuentra el método en la copia de trabajo")
    before = ast.analyze_all_methods(str(full_path))

    if not apply_candidate(full_path, current, main_code, new_methods):
        return reject("no se pudo insertar el candidato en el fichero")
    try:
        after = ast.analyze_all_methods(str(full_path))
    except ast.AnalyzerError as e:
        return reject(f"no parsea: {e}")
    finally:
        workspace.git_restore(work_path, rel_file)  # deshacer el cambio

    try:
        measured = cand.measure(before, after, target, declared_helpers=len(new_methods or []))
    except cand.InvalidCandidate as e:
        return reject(str(e))

    return {"technique": technique, "origin": origin, "tokens": tokens, "code": main_code,
            "new_methods": new_methods, **measured}, None


def select_best(candidates: list[dict], base_cc: int, base_cyclo: int) -> tuple[dict | None, float]:
    """
    Mejor candidato por S = ΔCC − λ·max(0, ΔCyclo); solo se aplica si S > 0.
    Empates: menor ciclomática, luego aleatorio (semilla fija). Regla en lib/scoring.py.
    """
    return scoring.select_best(candidates, base_cc, base_cyclo, CYCLO_PENALTY, RNG)


# ---------------------------------------------------------------------------
# Log
# ---------------------------------------------------------------------------

def log_entry(event: str, **fields):
    """Añade una entrada al log con su tipo de evento y la versión del esquema."""
    entry = {"event": event, "schema_version": refactor_log.SCHEMA_VERSION, **fields}
    if DRY_RUN:
        entry["dry_run"] = True
    entry.setdefault("timestamp", time.strftime("%Y-%m-%dT%H:%M:%S"))
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def log_rejected_candidate(project: str, file: str, start_line: int | None, signature: str,
                           technique: str, origin: str, reason: str) -> None:
    """Candidato generado por el LLM que no llega a medirse (no válido)."""
    log_entry(CANDIDATE, project=project, file=file, start_line=start_line,
              signature=signature, technique=technique, origin=origin, valid=False,
              reason=reason)


def log_decision(project: str, file: str, start_line: int, status: str, **fields) -> None:
    """Resultado final de un método en este pase (`status` decide la reanudación)."""
    log_entry(DECISION, project=project, file=file, start_line=start_line,
              status=status, **fields)


def _repo_commit() -> dict:
    """Commit del código del bucle y si tiene cambios sin commitear (reproducibilidad)."""
    repo = str(Path(__file__).resolve().parent)
    unknown = {"git_commit": None, "git_dirty": None}
    try:
        head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=30)
        dirty = subprocess.run(["git", "-C", repo, "status", "--porcelain",
                                "--untracked-files=no"],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return unknown
    if head.returncode != 0:
        return unknown
    return {"git_commit": head.stdout.strip(), "git_dirty": bool(dirty.stdout.strip())}


def run_config(client, args) -> dict:
    """Configuración de la ejecución: lo necesario para saber cómo se generó el log."""
    batch = REFACTOR_MODE == "batch"
    return dict(
        run_id=args.run_id,
        cyclo_penalty=CYCLO_PENALTY, max_cyclo_delta_pct=MAX_CYCLO_DELTA_PCT,
        cc_threshold=CC_THRESHOLD, seed=SEED, mode=REFACTOR_MODE,
        model=client.model, temperature=client.temperature,
        reasoning_effort=client.reasoning_effort, max_tokens=REFACTOR_MAX_TOKENS,
        batch_max_tokens=REFACTOR_BATCH_MAX_TOKENS if batch else None,
        batch_max_methods=REFACTOR_BATCH_MAX_METHODS if batch else None,
        batch_retries=REFACTOR_BATCH_RETRIES if batch else None,
        stream_fallback=REFACTOR_STREAM_FALLBACK,
        projects=sorted(args.project.split(",")) if args.project else None,
        limit=args.limit, dry_run=args.dry_run, **_repo_commit())


def check_resume_config(resume_path: Path, config: dict, fresh_projects: set[str] | None,
                        fresh: bool) -> str | None:
    """Motivo por el que no se puede continuar un log con esta configuración, o None.

    Mezclar en un log resultados de dos configuraciones (otro λ, otro modelo...) los hace
    incomparables. No cuentan las entradas que `--fresh` va a borrar.
    """
    if not resume_path.exists() or (fresh and fresh_projects is None):
        return None
    entries = refactor_log.read_log(resume_path)
    dropped = fresh_projects if fresh else set()
    if not any(refactor_log.event_of(e) == DECISION and not refactor_log.is_dry_run(e)
               and e.get("project") not in dropped for e in entries):
        return None
    previous = refactor_log.last_run_config(entries)
    if previous is None:
        print(f"[AVISO] {resume_path} no guarda con qué configuración se generó (log anterior "
              f"al esquema v2): comprueba que λ, el modelo y el modo son los mismos.")
        return None
    if previous.get("git_commit") != config.get("git_commit"):
        print(f"[AVISO] el código del bucle ha cambiado desde la última ejecución de "
              f"{resume_path} ({previous.get('git_commit')} → {config.get('git_commit')})")
    differences = refactor_log.config_differences(previous, config)
    if not differences:
        return None
    return (f"{resume_path} se generó con otra configuración:\n  - "
            + "\n  - ".join(differences)
            + "\nUsa --run-id <nombre> para una ejecución aparte, --fresh para empezar de cero "
              "o --force-resume para continuar de todos modos.")


# ---------------------------------------------------------------------------
# Tests (cronometraje empírico por proyecto)
# ---------------------------------------------------------------------------

def detect_build_tool(project_path: Path) -> str | None:
    if (project_path / "pom.xml").exists():
        return "mvn"
    if (project_path / "build.gradle").exists() or (project_path / "build.gradle.kts").exists():
        return "gradle"
    if (project_path / "build.xml").exists():
        return "ant"
    return None


def run_tests_timed(project_path: Path) -> dict | None:
    tool = detect_build_tool(project_path)
    if tool is None:
        return None
    cmds = {"mvn": ["mvn", "-q", "test"], "gradle": ["gradle", "test"], "ant": ["ant", "test"]}
    t0 = time.time()
    try:
        r = subprocess.run(cmds[tool], cwd=str(project_path), capture_output=True,
                           text=True, timeout=1800)
        return {
            "tool": tool,
            "wall_seconds": round(time.time() - t0, 1),
            "success": r.returncode == 0,
        }
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return {"tool": tool, "wall_seconds": None, "success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Bucle principal
# ---------------------------------------------------------------------------

def techniques_for(row) -> list[str]:
    """Técnicas activas (refactor_* = 1) de una fila del dataset clasificado."""
    return [t for t in TARGETS if int(row.get(t) or 0) == 1]


def locate_original(project: str, rel_file: str, start_line: int):
    """Localiza el método en el proyecto ORIGINAL y devuelve su identidad estable.

    Devuelve (orig_path, firma cualificada, métricas) o None si no se encuentra.
    La firma cualificada "Clase.nombre(tipos)" es única y sobrevive a los refactors.
    """
    orig_path = Path(PROJECTS_DIR) / project / rel_file
    orig_meta = ast.analyze_method(str(orig_path), start_line)
    if orig_meta is None:
        return None
    enclosing = orig_meta.get("enclosing_class") or ""
    locate_sig = f"{enclosing}.{orig_meta['method_signature']}" if enclosing \
        else orig_meta["method_signature"]
    return orig_path, locate_sig, orig_meta


def warn_if_different(orig_path: Path, orig_meta: dict, full_path: Path, base: dict) -> None:
    """Avisa si el método de la copia no es el del proyecto escaneado.

    Pasa si el proyecto ha cambiado desde que se creó la copia o si la copia ya tiene
    refactorizado ese método. Los finales de línea no cuentan.
    """
    if extract_source(orig_path, orig_meta).splitlines() \
            != extract_source(full_path, base).splitlines():
        print(f"[AVISO] {full_path}: {base['method_signature']} no es igual que en "
              f"{orig_path}; se refactoriza la versión de la copia. Usa --fresh o --run-id "
              f"para partir de copias nuevas.")


def generate_stream_candidates(client, project: str, work_path: Path, rel_file: str,
                               start_line: int, base: dict, techniques: list[str],
                               stats: dict, origin: str = "stream") -> list[dict]:
    """Genera candidatos en modo stream (una llamada LLM por técnica)."""
    candidates = []
    for t in techniques:
        candidate = try_technique(client, project, work_path, rel_file, start_line, base, t,
                                  origin=origin)
        if candidate is not None:
            candidates.append(candidate)
        stats["candidates"] += 1
    return candidates


def process_method(project: str, work_path: Path, row, client, dry_run: bool, stats: dict) -> str:
    """Procesa un método y devuelve su estado (checkpoint de reanudación)."""
    rel_file = str(row["file"])
    start_line = int(row["method_start_line"])
    full_path = work_path / rel_file
    if not full_path.is_file():
        stats["skipped_no_file"] += 1
        log_decision(project, rel_file, start_line, "no_file",
                     reason="archivo no existe en la copia")
        return "no_file"

    techniques = techniques_for(row)
    if not techniques:
        stats["skipped_no_technique"] += 1
        log_decision(project, rel_file, start_line, "no_technique")
        return "no_technique"

    # Identidad estable desde el ORIGINAL: firma cualificada (única y estable ante refactors)
    located = locate_original(project, rel_file, start_line)
    if located is None:
        stats["skipped_not_found"] += 1
        log_decision(project, rel_file, start_line, "not_found",
                     reason="método no localizado en el proyecto original")
        return "not_found"
    orig_path, locate_sig, orig_meta = located

    # Localizar en la COPIA por firma cualificada (estable ante cambios de línea)
    base = ast.analyze_method_by_signature(str(full_path), locate_sig)
    if base is None:
        stats["skipped_not_found"] += 1
        log_decision(project, rel_file, start_line, "not_found",
                     signature=orig_meta["method_signature"],
                     reason="método no localizado en la copia (firma cualificada)")
        return "not_found"
    warn_if_different(orig_path, orig_meta, full_path, base)

    candidates = generate_stream_candidates(client, project, work_path, rel_file, start_line,
                                            base, techniques, stats)
    return finalize_method(project, work_path, rel_file, start_line,
                           base["method_signature"], locate_sig,
                           int(base["cognitive_complexity"]),
                           int(base["cyclomatic_complexity"]),
                           candidates, dry_run, stats)


def _apply_cyclo_cap(project: str, rel_file: str, start_line: int, signature: str,
                     base_cc: int, base_cyclo: int, candidates: list[dict],
                     stats: dict) -> list[dict] | None:
    """Filtra candidatos por el cap opcional de ciclomática (0 = sin límite).

    Devuelve la lista permitida, o None si todos superan el cap (mantener original).
    """
    if MAX_CYCLO_DELTA_PCT <= 0:
        return candidates

    ref_cyclo = base_cyclo if base_cyclo > 0 else 1
    allowed = [c for c in candidates
               if (c["cyclo"] - ref_cyclo) / ref_cyclo * 100 <= MAX_CYCLO_DELTA_PCT]
    if allowed:
        if len(allowed) < len(candidates):
            log_entry(FILTER, project=project, file=rel_file, start_line=start_line,
                      signature=signature, base_cc=base_cc, base_cyclo=base_cyclo,
                      discarded=[c["technique"] for c in candidates
                                 if not any(c is a for a in allowed)],
                      reason=f"descartados candidatos con Δciclomática > {MAX_CYCLO_DELTA_PCT}%")
        return allowed

    stats["kept_original"] += 1
    log_decision(project, rel_file, start_line, "keep_original",
                 signature=signature, base_cc=base_cc, base_cyclo=base_cyclo,
                 decision="keep_original",
                 reason="todos los candidatos superan el límite de ciclomática (safety)")
    return None


def log_candidates(project: str, rel_file: str, start_line: int, signature: str,
                   base_cc: int, base_cyclo: int, candidates: list[dict],
                   applied: dict | None) -> None:
    """Registra cada candidato válido con su score; `kept` solo es True en el que se
    aplica al método (en ninguno si el método se queda como estaba)."""
    for c in candidates:
        tokens = {"tokens": c["tokens"]} if c["tokens"] is not None else {}
        log_entry(CANDIDATE, project=project, file=rel_file, start_line=start_line,
                  signature=signature, technique=c["technique"], origin=c["origin"],
                  base_cc=base_cc, base_cyclo=base_cyclo,
                  candidate_cc=c["cc"], candidate_cyclo=c["cyclo"],
                  candidate_loc=c["loc"], candidate_invocations=c["invocations"],
                  main_cc=c.get("main_cc"), extracted_cc=c.get("extracted_cc"),
                  main_cyclo=c.get("main_cyclo"), extracted_cyclo=c.get("extracted_cyclo"),
                  new_method_count=c.get("new_method_count"),
                  score=c.get("score"), **tokens,
                  valid=True, kept=(c is applied))


def apply_best_candidate(work_path: Path, rel_file: str, signature: str, locate_sig: str,
                         base_cc: int, best: dict, dry_run: bool, stats: dict) -> str | None:
    """Aplica el mejor candidato (re-localizando por firma) y lo deja o lo deshace.

    Devuelve cómo quedó (`kept+commit` o `kept(dry-run)`), o None si no se pudo aplicar.
    """
    full_path = work_path / rel_file
    current = ast.analyze_method_by_signature(str(full_path), locate_sig)
    if current is None or not apply_candidate(full_path, current, best["code"], best["new_methods"]):
        stats["apply_failed"] += 1
        return None

    if dry_run:
        workspace.git_restore(work_path, rel_file)
        decision = "kept(dry-run)"  # se registra como kept_dry_run
        stats["kept_dry_run"] += 1
    else:
        workspace.git_commit(
            work_path,
            f"refactor: {best['technique'].replace('refactor_', '')} CC {base_cc}->{best['cc']} "
            f"{rel_file} {signature}",
            rel_file,
        )
        decision = "kept+commit"
        stats["kept_committed"] += 1
    return decision


def finalize_method(project: str, work_path: Path, rel_file: str, start_line: int,
                    signature: str, locate_sig: str, base_cc: int, base_cyclo: int,
                    candidates: list[dict], dry_run: bool, stats: dict) -> str:
    """Elige por score, aplica de forma permanente, commitea y loguea."""
    if not candidates:
        stats["no_valid_candidate"] += 1
        log_decision(project, rel_file, start_line, "no_valid_candidate",
                     signature=signature, base_cc=base_cc, base_cyclo=base_cyclo,
                     reason="ninguna técnica generó un candidato válido")
        return "no_valid_candidate"

    # cap opcional de ciclomática (0 = sin límite)
    candidates = _apply_cyclo_cap(project, rel_file, start_line, signature,
                                  base_cc, base_cyclo, candidates, stats)
    if candidates is None:
        return "keep_original"

    # Selección por score penalizado: S = ΔCC − λ·max(0, ΔCyclo)
    best, score = select_best(candidates, base_cc, base_cyclo)
    where = dict(signature=signature, base_cc=base_cc, base_cyclo=base_cyclo)

    if score <= 0:
        log_candidates(project, rel_file, start_line, signature, base_cc, base_cyclo,
                       candidates, applied=None)
        stats["kept_original"] += 1
        log_decision(project, rel_file, start_line, "keep_original", **where,
                     decision="keep_original", best_technique=best["technique"], score=score,
                     reason=f"ninguna versión merece la pena (mejor score {score:.2f} <= 0)")
        return "keep_original"

    decision = apply_best_candidate(work_path, rel_file, signature, locate_sig, base_cc,
                                    best, dry_run, stats)
    log_candidates(project, rel_file, start_line, signature, base_cc, base_cyclo,
                   candidates, applied=best if decision else None)
    if decision is None:
        log_decision(project, rel_file, start_line, "apply_failed", **where,
                     best_technique=best["technique"], score=score,
                     reason="no se pudo aplicar el cambio")
        return "apply_failed"

    # La decisión no repite los campos candidate_* del candidato aplicado (es el de
    # kept=true); solo los resume como chosen_* (ver docs/log-schema.md).
    status = refactor_log.ACCEPTED_DRY_RUN if dry_run else refactor_log.ACCEPTED
    log_decision(project, rel_file, start_line, status, **where, decision=decision,
                 technique=best["technique"], chosen_cc=best["cc"],
                 chosen_cyclo=best["cyclo"], chosen_loc=best["loc"],
                 chosen_invocations=best["invocations"], score=score)
    stats["methods_refactored"] += 1
    return status


def batch_entry(project: str, work_path: Path, row) -> tuple[dict | None, str | None]:
    """Prepara un método para el batch: (entry, None) o (None, estado de error).
    El código que se envía al LLM es el de la copia, que es donde se aplica y se mide."""
    rel_file = str(row["file"])
    start_line = int(row["method_start_line"])
    full_path = work_path / rel_file
    if not full_path.is_file():
        return None, "no_file"
    techniques = techniques_for(row)
    if not techniques:
        return None, "no_technique"

    located = locate_original(project, rel_file, start_line)
    if located is None:
        return None, "not_found"
    orig_path, locate_sig, orig_meta = located

    base = ast.analyze_method_by_signature(str(full_path), locate_sig)
    if base is None:
        return None, "not_found"
    warn_if_different(orig_path, orig_meta, full_path, base)

    return {
        "project": project,
        "rel_file": rel_file,
        "start_line": start_line,
        "signature": base["method_signature"],
        "locate_sig": locate_sig,
        "techniques": techniques,
        "source": extract_source(full_path, base),
        "base": base,
        "base_cc": int(base["cognitive_complexity"]),
        "base_cyclo": int(base["cyclomatic_complexity"]),
    }, None


def _batch_tokens(entries: list[dict]) -> int:
    """Estima los tokens de SALIDA del batch (deben caber en max_tokens, con margen)."""
    return int(sum(len(e["source"]) // 3 * max(1, len(e["techniques"])) + 200
                   for e in entries))


def _batch_call(client, entries: list[dict], stats: dict) -> dict | None:
    """Una llamada batch (streaming + guardia de reloj); devuelve el JSON del LLM o None.

    Si las entradas llevan `errors` ({técnica: error}) es un reintento dirigido: se pide
    solo lo que falló, con su error exacto.
    """
    project = entries[0]["project"]
    retry = "errors" in entries[0]
    methods = []
    for i, e in enumerate(entries):
        m = {"id": i, "signature": e["signature"], "techniques": e["techniques"],
             "source": e["source"]}
        if retry:
            m["errors"] = e["errors"]
        methods.append(m)
    user = json.dumps({"methods": methods}, ensure_ascii=False)
    system = SYSTEM_PROMPT_BATCH_RETRY if retry else SYSTEM_PROMPT_BATCH
    est = _batch_tokens(entries)  # guardia adaptativa
    # Deadline TOTAL generoso: la salida de extract_method puede ser enorme (p. ej.
    # ~90k tokens en un método grande). El corte por stream silencioso lo hace
    # LLM_STALL_TIMEOUT en el cliente, así que aquí podemos permitir mucho tiempo.
    guard = max(REFACTOR_BATCH_TIMEOUT, min(2400, int(est / 30) * 3 + 300))
    where = dict(project=project, mode="batch", retry=retry, methods=len(entries),
                 start_lines=[e["start_line"] for e in entries])
    attempts = 3
    for attempt in range(attempts):
        try:
            data, usage = client.chat_json([
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ], max_tokens=REFACTOR_BATCH_MAX_TOKENS, timeout=guard, stream=True)
            log_entry(LLM_CALL, **where, ok=True, **token_usage(usage))
            return data
        except llm_client.LLMError as e:
            stats["llm_errors"] += 1
            log_entry(LLM_CALL, **where, ok=False, reason=f"LLM error: {e}",
                      **token_usage(e.usage))
            if not e.retryable:  # p. ej. truncada: repetirla no sirve, partir el lote sí
                break
            if attempt < attempts - 1:
                time.sleep(3 ** attempt)
    return None


def _group_refactors(data: dict | None) -> dict[int, list[dict]]:
    by: dict[int, list[dict]] = {}
    for r in (data or {}).get("refactors") or []:
        if isinstance(r, dict) and isinstance(r.get("id"), int):
            by.setdefault(r["id"], []).append(r)
    return by


def _evaluate_batch_method(work_path: Path, entry: dict, refactors: list[dict],
                           stats: dict) -> tuple[list[dict], dict[str, str]]:
    """Evalúa los refactors de un método. Devuelve (candidatos, {técnica: error}) con
    las técnicas pedidas que no han dado ningún candidato válido."""
    candidates = []
    errors = {}
    origin = "batch_retry" if "errors" in entry else "batch"
    where = dict(project=entry["project"], file=entry["rel_file"],
                 start_line=entry["start_line"], signature=entry["signature"], origin=origin)
    for r in refactors:
        technique = r.get("technique")
        main_code = r.get("main_method") or ""
        new_methods = r.get("new_methods") or []
        if technique not in entry["techniques"]:
            log_rejected_candidate(**where, technique=str(technique),
                                   reason=f"técnica '{technique}' no permitida")
            continue
        if not looks_like_java_method(main_code):
            errors[technique] = "salida vacía o demasiado corta"
            log_rejected_candidate(**where, technique=technique,
                                   reason="salida del LLM vacía o demasiado corta")
            continue
        candidate, reason = evaluate_candidate(work_path, entry["rel_file"], entry["base"],
                                               technique, main_code, new_methods,
                                               entry["project"], origin=origin,
                                               start_line=entry["start_line"])
        if candidate is not None:
            candidates.append(candidate)
        else:
            errors[technique] = reason
        stats["candidates"] += 1

    solved = {c["technique"] for c in candidates}
    failed = {}
    for technique in entry["techniques"]:
        if technique in solved:
            continue
        if technique not in errors:
            errors[technique] = "el LLM no devolvió ningún refactor con esta técnica"
            log_rejected_candidate(**where, technique=technique, reason=errors[technique])
        failed[technique] = errors[technique]
    return candidates, failed


def _retry_batch(client, work_path: Path, failed: dict[int, dict], found: dict[int, list],
                 stats: dict, retries_left: int) -> dict[int, dict]:
    """Reintenta cada pareja método–técnica que falló, con su error exacto.

    `failed` asocia la posición de cada método en el lote con su entrada reducida a las
    técnicas pendientes. Añade los candidatos a `found` y devuelve lo que siga pendiente.
    """
    while failed and retries_left > 0:
        retries_left -= 1
        stats["batch_retries"] += 1
        data = _batch_call(client, list(failed.values()), stats)
        if data is None:
            # si el reintento falla del todo, partir y reintentar cada mitad
            if len(failed) > 1:
                items = list(failed.items())
                mid = len(items) // 2
                return {i: e for half in (items[:mid], items[mid:])
                        for i, e in _retry_batch(client, work_path, dict(half), found,
                                                 stats, retries_left).items()}
            break
        by_id = _group_refactors(data)
        pending = {}
        for pos, (i, e) in enumerate(failed.items()):
            candidates, errors = _evaluate_batch_method(work_path, e, by_id.get(pos, []), stats)
            found[i].extend(candidates)
            if errors:
                pending[i] = _only_failed(e, errors)
        failed = pending
    return failed


def _only_failed(entry: dict, errors: dict[str, str]) -> dict:
    """La entrada de un método reducida a las técnicas que han fallado."""
    return {**entry, "techniques": list(errors), "errors": errors}


def _finish_batch_method(client, work_path: Path, entry: dict, candidates: list[dict],
                         failed: dict[str, str], dry_run: bool, stats: dict) -> str:
    """Último intento individual (modo stream) para las técnicas que siguen fallando y
    decisión del método. Sin ningún candidato registra llm_error, que se reintentará al
    reanudar. Devuelve el estado final."""
    if failed and REFACTOR_STREAM_FALLBACK:
        candidates = candidates + generate_stream_candidates(
            client, entry["project"], work_path, entry["rel_file"], entry["start_line"],
            entry["base"], list(failed), stats, origin="stream_fallback")
    if not candidates:
        stats["llm_errors"] += 1
        reason = " | ".join(dict.fromkeys(failed.values()))
        log_decision(entry["project"], entry["rel_file"], entry["start_line"], "llm_error",
                     signature=entry["signature"], base_cc=entry["base_cc"],
                     base_cyclo=entry["base_cyclo"],
                     reason=f"falló tras reintentos: {reason[:200]} (batch+stream)")
        return "llm_error"
    return finalize_method(entry["project"], work_path, entry["rel_file"], entry["start_line"],
                           entry["signature"], entry["locate_sig"], entry["base_cc"],
                           entry["base_cyclo"], candidates, dry_run, stats)


def process_batch(client, work_path: Path, entries: list[dict], dry_run: bool,
                  stats: dict) -> list[str]:
    """Procesa un lote: una llamada grande + reintentos de las técnicas fallidas; luego
    decide y aplica cada método con los criterios habituales."""
    data = _batch_call(client, entries, stats)

    # Fallo total del lote (sin JSON válido): partir por la mitad y, en el caso
    # base (un único método), intentar el fallback stream.
    if data is None:
        if len(entries) > 1:
            mid = len(entries) // 2
            return (process_batch(client, work_path, entries[:mid], dry_run, stats)
                    + process_batch(client, work_path, entries[mid:], dry_run, stats))
        entry = entries[0]
        failed = dict.fromkeys(entry["techniques"],
                               "el batch no respondió JSON válido (incl. en solitario)")
        return [_finish_batch_method(client, work_path, entry, [], failed, dry_run, stats)]

    # Evaluación inicial: candidatos de cada método y técnicas que hay que reintentar
    by_id = _group_refactors(data)
    found: dict[int, list] = {}
    failed: dict[int, dict] = {}
    for i, e in enumerate(entries):
        found[i], errors = _evaluate_batch_method(work_path, e, by_id.get(i, []), stats)
        if errors:
            failed[i] = _only_failed(e, errors)

    # Reintentos dirigidos con feedback del error exacto
    failed = _retry_batch(client, work_path, failed, found, stats, REFACTOR_BATCH_RETRIES)

    # Decidir y aplicar cada método (mismo criterio que stream)
    return [_finish_batch_method(client, work_path, e, found[i],
                                 failed[i]["errors"] if i in failed else {}, dry_run, stats)
            for i, e in enumerate(entries)]


def parse_args():
    parser = argparse.ArgumentParser(description="Bucle de refactorización con LLM")
    parser.add_argument("--project", help="Proyecto concreto (carpeta en projects/)")
    parser.add_argument("--limit", type=int,
                        help="Máximo de métodos con técnica a procesar en esta ejecución (no "
                        "cuentan los ya resueltos ni los que no tienen técnica)")
    parser.add_argument("--dry-run", action="store_true",
                        help="No deja cambios ni commits en las copias; lo que registra en el "
                        "log no cuenta al reanudar ni en los resultados")
    parser.add_argument("--run-id", type=refactor_log.check_run_id,
                        help="Nombre de la ejecución: usa su propio log "
                        "(data/refactor_log_<run-id>.jsonl) y sus propias copias (out/<run-id>/)")
    parser.add_argument("--fresh", action="store_true",
                        help="Empieza de cero: borra el log y vuelve a crear las copias desde "
                        "projects/ (los refactors anteriores quedan en una rama previa/<fecha>). "
                        "Con --project, solo esos proyectos. Con --dry-run no borra nada")
    parser.add_argument("--force-resume", action="store_true",
                        help="Reanuda aunque el log se generara con otra configuración")
    parser.add_argument("--log", help="Fichero de log de salida (default data/refactor_log.jsonl "
                        "o el de --run-id)")
    parser.add_argument("--resume", help="Fichero del que leer los métodos ya hechos para "
                        "reanudar (default: el mismo que --log)")
    parser.add_argument("--quiet", action="store_true",
                        help="Sin línea de progreso en vivo (usar en ejecuciones paralelas)")
    return parser.parse_args()


def _prepare_workspaces(own_projects, work_dir: Path, fresh: bool = False) -> dict[str, Path]:
    """Crea/reutiliza las copias de trabajo y limpia restos de ejecuciones interrumpidas."""
    pairs = workspace.ensure_workspace(PROJECTS_DIR, str(work_dir), only=own_projects, fresh=fresh)
    for name, path in pairs:
        leftovers = workspace.clean_leftovers(path)
        if leftovers:
            print(f"[limpieza] {name}: se deshacen {len(leftovers)} cambios sin commitear de la "
                  f"copia (ejecución anterior interrumpida):\n  " + "\n  ".join(leftovers[:20])
                  + ("\n  ..." if len(leftovers) > 20 else ""))
    return {name: path for name, path in pairs}


def load_classified_dataset(args) -> "pd.DataFrame | None":
    """Lee el dataset clasificado y lo filtra por --project (None si no existe)."""
    if not CLASSIFIED_DATASET.is_file():
        print(f"ERROR: no existe el dataset clasificado {CLASSIFIED_DATASET}. "
              f"Ejecuta main.py, data/aggregate_method_data.py y metrics_classifier.py.")
        return None
    dataset = pd.read_csv(CLASSIFIED_DATASET)
    if args.project:
        selected = set(args.project.split(","))
        dataset = dataset[dataset["project"].isin(selected)]
    return dataset


def _pending_rows(project: str, df, done_keys: set, limit_left: int | None,
                  progress: "Progress") -> tuple[list, int]:
    """Separa las filas ya procesadas (reanudación) de las pendientes.

    `limit_left` es el cupo restante de --limit (None = sin límite) y solo lo gastan los
    métodos pendientes con alguna técnica, que son los que llaman al LLM. Devuelve
    (pendientes, cupo gastado).
    """
    pending = []
    used = 0
    for _, row in df.iterrows():
        if limit_left is not None and used >= limit_left:
            break
        key = (project, str(row["file"]), int(row["method_start_line"]))
        if key in done_keys:
            progress.update("reanudado", labeled=False, resumed=True)
            continue
        pending.append((key, row))
        used += bool(techniques_for(row))
    return pending, used


def _run_batch_chunk(project: str, work_path: Path, chunk: list[dict], client,
                     dry_run: bool, done_keys: set, stats: dict, progress: "Progress") -> None:
    """Procesa un trozo de lote y actualiza los checkpoints y el progreso."""
    for ent, status in zip(chunk, process_batch(client, work_path, chunk, dry_run, stats)):
        done_keys.add((project, ent["rel_file"], ent["start_line"]))
        progress.update(status, labeled=True)


def _process_pending_batch(project: str, work_path: Path, pending: list, client,
                           dry_run: bool, done_keys: set, stats: dict,
                           progress: "Progress") -> None:
    """Modo batch: prepara las entradas, trocea por límites y procesa cada lote."""
    entries = []
    for key, row in pending:
        ent, err = batch_entry(project, work_path, row)
        if ent is None:
            if err == "no_technique":
                stats["skipped_no_technique"] += 1
            elif err == "no_file":
                stats["skipped_no_file"] += 1
            else:
                stats["skipped_not_found"] += 1
            reasons = {"not_found": "método no localizado en el proyecto original o en la copia",
                       "no_file": "archivo no existe en la copia"}
            extra = {"reason": reasons[err]} if err in reasons else {}
            log_decision(project, str(row["file"]), int(row["method_start_line"]), err, **extra)
            done_keys.add(key)
            progress.update(err, labeled=err not in ("no_file", "no_technique", "not_found"))
            continue
        entries.append(ent)
        # Trocear por nº de métodos y presupuesto de tokens de salida
        # (dejamos siempre al menos 1 en `entries`)
        if len(entries) > 1 and (
                len(entries) > REFACTOR_BATCH_MAX_METHODS
                or _batch_tokens(entries) > REFACTOR_BATCH_OUTPUT_BUDGET):
            chunk, entries = entries[:-1], [entries[-1]]
            _run_batch_chunk(project, work_path, chunk, client, dry_run,
                             done_keys, stats, progress)
    if entries:
        _run_batch_chunk(project, work_path, entries, client, dry_run,
                         done_keys, stats, progress)


def _process_pending_stream(project: str, work_path: Path, pending: list, client,
                            dry_run: bool, done_keys: set, stats: dict,
                            progress: "Progress") -> None:
    """Modo stream: una llamada LLM por técnica y método."""
    for key, row in pending:
        status = process_method(project, work_path, row, client, dry_run, stats)
        done_keys.add(key)  # checkpoint en memoria ante cortes
        progress.update(status, labeled=status not in ("no_file", "no_technique", "not_found"))


def _maybe_baseline_tests(project: str, work_path: Path, dry_run: bool) -> dict | None:
    """Baseline de la suite del proyecto antes de refactorizar (REFACTOR_RUN_TESTS)."""
    if RUN_TESTS not in ("auto", "always") or dry_run:
        return None
    tool = detect_build_tool(work_path)
    has_tests = (work_path / "src" / "test").exists() or (work_path / "test").exists()
    if tool and (RUN_TESTS == "always" or has_tests):
        print(f"[tests] baseline {project} ...")
        return run_tests_timed(work_path)
    return None


def _run_after_tests(project: str, work_path: Path, baseline: dict | None) -> None:
    """Repite la suite tras el pase del proyecto y registra los tiempos."""
    if baseline is None:
        return
    after = run_tests_timed(work_path)
    log_entry(TESTS, project=project,
              baseline_seconds=baseline.get("wall_seconds"),
              baseline_success=baseline.get("success"),
              after_seconds=after.get("wall_seconds") if after else None,
              after_success=after.get("success") if after else None)
    print(f"[tests] {project}: baseline={baseline} after={after}")


def main():
    args = parse_args()

    global LOG_PATH, DRY_RUN
    DRY_RUN = args.dry_run
    if args.log or args.run_id:
        LOG_PATH = Path(args.log) if args.log else refactor_log.log_path(DATA_DIR, args.run_id)
    resume_path = Path(args.resume) if args.resume else LOG_PATH
    work_dir = Path(WORK_DIR) / args.run_id if args.run_id else Path(WORK_DIR)
    own_projects = set(args.project.split(",")) if args.project else None
    reset = args.fresh and not args.dry_run  # un dry-run no borra resultados

    try:
        ast.check_requirements()
    except ast.AnalyzerError as e:
        sys.exit(f"ERROR: {e}")
    client = llm_client.LLMClient()
    if client.missing_required_key:
        sys.exit(f"ERROR: {client.base_url} necesita una clave y LLM_API_KEY no está definida "
                 f"en .env")
    if not client.api_key:
        print(f"[AVISO] LLM_API_KEY no está definida: las peticiones a {client.base_url} van "
              f"sin clave (correcto con un servidor local como Ollama)")

    print("Config:")
    print(f"  WORK_DIR={work_dir} CC_THRESHOLD={CC_THRESHOLD} "
          f"CYCLO_PENALTY={CYCLO_PENALTY} MAX_CYCLO_DELTA_PCT={MAX_CYCLO_DELTA_PCT} "
          f"SEED={SEED} REFACTOR_MAX_TOKENS={REFACTOR_MAX_TOKENS} RUN_TESTS={RUN_TESTS}")
    print(f"  MODO={REFACTOR_MODE}"
          + (f" BATCH_MAX_TOKENS={REFACTOR_BATCH_MAX_TOKENS}" if REFACTOR_MODE == "batch" else ""))
    print(f"  LLM: {client.base_url}  model={client.model}  "
          f"reasoning_effort={client.reasoning_effort}")
    print(f"  LOG={LOG_PATH}")

    config = run_config(client, args)
    if not args.dry_run and not args.force_resume:
        conflict = check_resume_config(resume_path, config, own_projects, args.fresh)
        if conflict:
            sys.exit(f"ERROR: {conflict}")

    if reset:
        refactor_log.forget(LOG_PATH, own_projects)
        print("[fresh] log reiniciado" + (f" para {args.project}" if own_projects else ""))

    # Panel de progreso en una consola aparte (si SHOW_TERMINAL=1). Los workers de
    # run_parallel se lanzan con --quiet, así que no abren su propio panel.
    if not args.quiet:
        progress_monitor.maybe_launch_terminal(DATA_DIR, LOG_PATH)

    work_map = _prepare_workspaces(own_projects, work_dir, fresh=reset)

    stats = {k: 0 for k in [
        "skipped_no_file", "skipped_no_technique", "skipped_not_found",
        "candidates", "no_valid_candidate", "kept_original", "kept_committed",
        "kept_dry_run", "apply_failed", "methods_refactored", "llm_errors",
        "batch_retries",
    ]}

    dataset = load_classified_dataset(args)
    if dataset is None:
        return

    log_entry(RUN_CONFIG, **config)

    done_keys = set() if args.fresh else load_done_keys(resume_path)
    if done_keys:
        print(f"[resume] {len(done_keys)} métodos ya procesados; se reanudará desde ahí")

    total = len(dataset)
    labeled_total = int((dataset[TARGETS].sum(axis=1) > 0).sum())
    progress = Progress(total, labeled_total, quiet=args.quiet)

    total_processed = 0
    for project, df in dataset.groupby("project", sort=True):
        if project not in work_map:
            continue
        work_path = work_map[project]
        test_baseline = _maybe_baseline_tests(project, work_path, args.dry_run)
        print(f"\n=== {project} ({len(df)} métodos) ===")

        remaining = args.limit - total_processed if args.limit else None
        pending, used = _pending_rows(project, df, done_keys, remaining, progress)
        total_processed += used

        if REFACTOR_MODE == "batch":
            _process_pending_batch(project, work_path, pending, client, args.dry_run,
                                   done_keys, stats, progress)
        else:
            _process_pending_stream(project, work_path, pending, client, args.dry_run,
                                    done_keys, stats, progress)

        _run_after_tests(project, work_path, test_baseline)

        if args.limit and total_processed >= args.limit:
            break

    progress.finish()
    print("\n--- Resumen ---")
    for k, v in stats.items():
        print(f"  {k}: {v}")
    print(f"Log: {LOG_PATH}")
    print("Para reanudar una ejecución interrumpida, vuelve a ejecutar el mismo comando "
          "(los métodos ya procesados se saltan).")


if __name__ == "__main__":
    main()