"""Lanzador paralelo del bucle de refactorización.

Reparte los proyectos entre N workers (cada uno en su propio proceso y log), de forma
que todos tengan un número parecido de métodos con técnica, y fusiona los logs parciales
en el principal. Cada proyecto lo procesa un solo
worker (sin conflictos git) y cada worker usa un OPENCODE_SESSION_ID distinto.
Con SHOW_TERMINAL=1 abre una consola aparte con el panel de progreso.

Con --run-id la ejecución usa su propio log y sus propias copias de trabajo. Sin él,
todos los workers trabajan en WORK_DIR, cada uno en las copias de sus proyectos.

Uso:
    python run_parallel.py -n 4 [--run-id ID] [--fresh] [--dry-run --limit N] [--resume F]
"""

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from lib import (ast_analyzer, config, llm_client, progress_monitor, refactor_log,  # noqa: E402
                 run_log)
from lib.dataset import DatasetError, labelled, load_classified  # noqa: E402


def project_groups(projects_dir: Path, workers: int, selected: set[str] | None = None,
                   weights: dict[str, int] | None = None) -> list[list[str]]:
    """Reparte los proyectos (o solo `selected`) entre los workers.

    Asigna primero los proyectos con más trabajo (`weights`), cada uno al worker que menos
    lleve. Un proyecto no se divide, así que uno muy grande marca la duración mínima.
    """
    weights = weights or {}
    projects = sorted(p.name for p in projects_dir.iterdir()
                      if p.is_dir() and (selected is None or p.name in selected))
    groups: list[list[str]] = [[] for _ in range(workers)]
    for p in sorted(projects, key=lambda p: -weights.get(p, 0)):
        lightest = min(groups, key=lambda g: (sum(weights.get(q, 0) for q in g), len(g)))
        lightest.append(p)
    return [sorted(g) for g in groups if g]


def merge_worker_logs(main_log: Path) -> int:
    """Fusiona los logs de worker en el principal y los borra; devuelve nº de entradas."""
    worker_logs = refactor_log.worker_logs(main_log)
    if not worker_logs:
        return 0
    entries = []
    for wl in worker_logs:
        for line in wl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    entries.sort(key=lambda e: e.get("timestamp", ""))
    with main_log.open("a", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    for wl in worker_logs:
        wl.unlink()
    return len(entries)


def launch_worker(cmd: list[str], env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(cmd, cwd=str(ROOT), env=env)


def check_config(cfg: config.Config, args, log: Path, selected: set[str] | None) -> None:
    """Se detiene si el log se generó con otra configuración, antes de tocar nada."""
    current = run_log.run_config(cfg, llm_client.LLMClient(cfg=cfg), args.run_id, selected,
                                 args.limit, args.dry_run, args.methods_file)
    conflict = run_log.resume_conflict(log, current, selected, args.fresh)
    if conflict:
        sys.exit(f"ERROR: {conflict}")


def main():
    parser = argparse.ArgumentParser(description="Lanzador paralelo del bucle de refactorización")
    parser.add_argument("-n", "--workers", type=int, default=2, help="Número de workers (default 2)")
    parser.add_argument("--run-id", type=refactor_log.check_run_id,
                        help="Nombre de la ejecución: log y copias de trabajo propios")
    parser.add_argument("--fresh", action="store_true",
                        help="Empieza de cero: borra el log y vuelve a crear las copias desde "
                        "projects/ (con --projects, solo las de esos proyectos)")
    parser.add_argument("--force-resume", action="store_true",
                        help="Reanuda aunque el log se generara con otra configuración")
    parser.add_argument("--dry-run", action="store_true",
                        help="No deja cambios ni commits, ni cuenta al reanudar")
    parser.add_argument("--limit", type=int, default=None,
                        help="Máximo de métodos con técnica por worker (pruebas)")
    parser.add_argument("--methods-file", type=Path,
                        help="CSV con los métodos que hay que procesar (ver sample_methods.py)")
    parser.add_argument("--projects", help="Solo estos proyectos (comma-separated)")
    parser.add_argument("--resume",
                        help="Fichero con los métodos ya hechos (def: el log de la ejecución)")
    args = parser.parse_args()
    cfg = config.load()
    main_log = refactor_log.log_path(cfg.data_dir, args.run_id)
    selected = set(args.projects.split(",")) if args.projects else None

    try:
        # antes de borrar nada con --fresh
        ast_analyzer.check_requirements()
        dataset = load_classified(cfg.classified_dataset, selected, args.methods_file)
    except (ast_analyzer.AnalyzerError, DatasetError) as e:
        sys.exit(f"ERROR: {e}")

    merged = merge_worker_logs(main_log)
    if not args.dry_run and not args.force_resume:
        check_config(cfg, args, Path(args.resume) if args.resume else main_log, selected)
    if args.fresh and not args.dry_run:
        refactor_log.forget(main_log, selected)
        print("[fresh] log reiniciado")
    elif merged:
        print(f"[resume] fusionadas {merged} entradas de logs de worker anteriores")

    weights = dataset[labelled(dataset)]["project"].value_counts().to_dict()
    # con --methods-file, solo los proyectos que tienen algún método en la lista
    groups = project_groups(cfg.projects_dir, max(1, args.workers),
                            set(dataset["project"]) if args.methods_file else selected, weights)
    if not groups:
        print("No hay proyectos que procesar.")
        return

    print(f"{len(groups)} workers:")
    for i, g in enumerate(groups):
        print(f"  worker {i}: {', '.join(g)} "
              f"({sum(weights.get(p, 0) for p in g)} métodos con técnica)")

    # Panel de progreso en una consola aparte (si SHOW_TERMINAL=1)
    progress_monitor.maybe_launch_terminal(cfg.data_dir, main_log)

    procs = []
    for idx, group in enumerate(groups):
        worker_log = refactor_log.worker_log_path(main_log, idx)
        cmd = [sys.executable, str(ROOT / "refactor_loop.py"),
               "--project", ",".join(group),
               "--log", str(worker_log),
               "--resume", args.resume or str(main_log),
               "--quiet"]
        if args.run_id:
            cmd.extend(["--run-id", args.run_id])
        if args.force_resume:
            cmd.append("--force-resume")
        if args.fresh:
            cmd.append("--fresh")
        if args.dry_run:
            cmd.append("--dry-run")
        if args.methods_file:
            cmd.extend(["--methods-file", str(args.methods_file.resolve())])
        if args.limit:
            cmd.extend(["--limit", str(args.limit)])
        env = os.environ.copy()
        env["OPENCODE_SESSION_ID"] = str(uuid.uuid4())
        print(f"  lanzando worker {idx}: {' '.join(cmd)}")
        procs.append((idx, launch_worker(cmd, env)))

    codes = {}
    for idx, p in procs:
        p.wait()
        codes[idx] = p.returncode
        print(f"  worker {idx} terminado (exit={p.returncode})")

    n = merge_worker_logs(main_log)
    bad = [idx for idx, c in codes.items() if c != 0]
    print("--- Fin paralelo ---")
    print(f"workers con error: {bad if bad else 'ninguno'} | entradas fusionadas: {n}")
    print(f"log principal: {main_log}")


if __name__ == "__main__":
    main()
