"""
Escritura del log de una ejecución y comprobaciones para reanudarla.

El esquema está en docs/log-schema.md; la lectura y los recuentos, en lib/refactor_log.py.
"""

import json
import subprocess
import threading
import time
from pathlib import Path

from lib import config, refactor_log
from lib.refactor_log import CANDIDATE, DECISION

# Estados que no se reintentan al reanudar. Los demás (llm_error, not_found,
# no_valid_candidate, apply_failed) sí.
SETTLED_STATUSES = {"kept", "keep_original", "no_technique", "no_file"}


class RunLog:
    """Log JSONL de una ejecución. Con `dry_run`, sus entradas se marcan y no cuentan
    como resultados ni al reanudar."""

    def __init__(self, path: Path, dry_run: bool = False):
        self.path = path
        self.dry_run = dry_run
        self._lock = threading.Lock()

    def write(self, event: str, **fields) -> None:
        """Añade una entrada con su tipo de evento y la versión del esquema."""
        entry = {"event": event, "schema_version": refactor_log.SCHEMA_VERSION, **fields}
        if self.dry_run:
            entry["dry_run"] = True
        entry["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._lock, open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def rejected(self, **fields) -> None:
        """Candidato del LLM que no se ha podido medir."""
        self.write(CANDIDATE, **fields, valid=False)

    def decision(self, **fields) -> None:
        """Resultado final de un método en este pase (`status` decide la reanudación)."""
        self.write(DECISION, **fields)


def settled_methods(path: Path) -> set[tuple[str, str, int]]:
    """Métodos (proyecto, fichero, línea) ya resueltos en un log: no se repiten al reanudar."""
    if not path.exists():
        return set()
    return {refactor_log.method_key(e) for e in refactor_log.read_log(path)
            if e.get("status") in SETTLED_STATUSES and not refactor_log.is_dry_run(e)
            and refactor_log.method_key(e) is not None}


def _repo_commit() -> dict:
    """Commit del código del bucle y si tiene cambios sin commitear (reproducibilidad)."""
    unknown = {"git_commit": None, "git_dirty": None}
    git = ["git", "-C", str(config.ROOT)]
    try:
        head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
        dirty = subprocess.run([*git, "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return unknown
    if head.returncode != 0:
        return unknown
    return {"git_commit": head.stdout.strip(), "git_dirty": bool(dirty.stdout.strip())}


def run_config(cfg: config.Config, client, run_id: str | None, projects: set[str] | None,
               limit: int | None, dry_run: bool, methods_file: Path | None = None) -> dict:
    """Configuración de la ejecución: lo necesario para saber cómo se generó el log."""
    batch = cfg.mode == "batch"
    return dict(
        run_id=run_id,
        cyclo_penalty=cfg.cyclo_penalty, max_cyclo_delta_pct=cfg.max_cyclo_delta_pct,
        cc_threshold=cfg.cc_threshold, seed=cfg.seed, strategy=cfg.strategy,
        max_steps=cfg.max_steps, mode=cfg.mode,
        model=client.model, base_url=client.base_url, temperature=client.temperature,
        reasoning_effort=client.reasoning_effort, max_tokens=cfg.max_tokens,
        batch_max_tokens=cfg.batch_max_tokens if batch else None,
        batch_max_methods=cfg.batch_max_methods if batch else None,
        llm_concurrency=cfg.llm_concurrency, retries=cfg.retries,
        stream_fallback=cfg.stream_fallback if batch else None,
        projects=sorted(projects) if projects else None,
        methods_file=methods_file.name if methods_file else None, limit=limit, dry_run=dry_run, **_repo_commit())


def resume_conflict(path: Path, current: dict, projects: set[str] | None, fresh: bool) -> str | None:
    """Motivo por el que no se puede continuar un log con esta configuración, o None.

    Mezclar en un log resultados de dos configuraciones (otro λ, otro modelo...) los hace
    incomparables. No cuentan las entradas que `--fresh` va a borrar.
    """
    if not path.exists() or (fresh and projects is None):
        return None
    entries = refactor_log.read_log(path)
    dropped = projects if fresh else set()
    if not any(refactor_log.event_of(e) == DECISION and not refactor_log.is_dry_run(e)
               and e.get("project") not in dropped for e in entries):
        return None
    previous = refactor_log.last_run_config(entries)
    if previous is None:
        print(f"[AVISO] {path} no guarda con qué configuración se generó (log anterior "
              f"al esquema v2): comprueba que λ, el modelo y el modo son los mismos.")
        return None
    if previous.get("git_commit") != current.get("git_commit"):
        print(f"[AVISO] el código del bucle ha cambiado desde la última ejecución de "
              f"{path} ({previous.get('git_commit')} → {current.get('git_commit')})")
    differences = refactor_log.config_differences(previous, current)
    if not differences:
        return None
    return (f"{path} se generó con otra configuración:\n  - "
            + "\n  - ".join(differences)
            + "\nUsa --run-id <nombre> para una ejecución aparte, --fresh para empezar de cero "
              "o --force-resume para continuar de todos modos.")
