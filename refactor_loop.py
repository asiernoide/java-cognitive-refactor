"""
Bucle de refactorización con LLM.

Lee el dataset clasificado y, para cada método con alguna técnica recomendada:

    preparar    localizarlo en la copia de trabajo (out/) y medirlo
    generar     pedir al LLM un refactor por técnica
    evaluar     medir cada refactor insertado en su fichero, en memoria
    reintentar  las técnicas rechazadas, con su error exacto
    decidir     aplicar y commitear el mejor si S = ΔCC − λ·max(0, ΔCyclo) > 0

REFACTOR_MODE solo cambia cómo se pregunta (lib/generation.py): `stream`, una petición por
técnica; `batch`, varios métodos por petición. projects/ no se modifica nunca.

Log: una línea JSON por evento (docs/log-schema.md). `python -m lib.refactor_log LOG` lo
resume. Configuración: variables REFACTOR_*, LLM_* y de rutas (lib/config.py).

Uso:
    python refactor_loop.py [--project X] [--limit N] [--dry-run]
                           [--run-id ID] [--fresh] [--log F] [--resume F]
                           [--force-resume] [--quiet]
    python run_parallel.py -n 4 [--run-id ID] [--fresh] [--resume F]
"""

import argparse
import os
import sys
import threading
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from lib import ast_analyzer as ast
from lib import (build_tool, candidates, config, llm_client, progress_monitor,
                 refactor_log, run_log, scoring, workspace)
from lib.candidates import InvalidCandidate
from lib.dataset import DatasetError, labelled, load_classified
from lib.generation import BatchCalls, Method, Request, SingleCalls
from lib.java_source import JavaFile
from lib.progress import Progress
from lib.refactor_log import CANDIDATE, FILTER, RUN_CONFIG, TESTS
from lib.techniques import TARGETS, candidates_to_request, is_alternative
from metrics_classifier import classify_from_metrics


class NotPrepared(Exception):
    """Un método que no llega al LLM. `status` es su estado final."""

    def __init__(self, status: str, reason: str | None = None):
        super().__init__(reason or status)
        self.status = status
        self.reason = reason


@dataclass
class Outcome:
    """Lo que se ha conseguido de un método en un paso. Solo hay más de uno con
    REFACTOR_MAX_STEPS > 1."""
    method: Method                                        # lo que se refactoriza en este paso
    base_cyclo: int                                       # ciclomática del método del dataset
    # Métricas de todo el código del método antes de este paso, y sus métodos: el del dataset
    # y los que se le hayan extraído
    total: dict[str, int]
    own: frozenset
    candidates: list[dict] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # técnica sin candidato: motivo
    answered: bool = False                                # el LLM ha devuelto algo para él
    # Paso siguiente. Parte del código que deja `continues`, uno de los candidatos
    following: "Outcome | None" = None
    continues: dict | None = None

    @classmethod
    def first(cls, method: Method) -> "Outcome":
        total = {short: int(method.base[metric]) for short, metric in candidates.METRICS.items()}
        return cls(method, method.cyclo, total, frozenset([candidates.method_id(method.base)]))

    def total_with(self, candidate: dict) -> dict[str, int]:
        """Métricas de todo el código del método si se aplica el candidato."""
        return {short: self.total[short] - int(self.method.base[metric]) + candidate[short]
                for short, metric in candidates.METRICS.items()}


# ---------------------------------------------------------------------------
# Preparar
# ---------------------------------------------------------------------------

def techniques_for(row) -> tuple[str, ...]:
    """Técnicas activas (refactor_* = 1) de una fila del dataset clasificado."""
    return tuple(t for t in TARGETS if int(row.get(t) or 0) == 1)


def prepare(cfg: config.Config, project: str, work_path: Path, row) -> Method:
    """Localiza y mide un método en la copia de trabajo. Lanza NotPrepared si no se puede.

    La línea del dataset solo vale en el proyecto original. De ahí se saca la firma con su
    clase, que es única y no cambia con los refactors, y con ella se busca en la copia.
    """
    rel_file, start_line = str(row["file"]), int(row["method_start_line"])
    full_path = work_path / rel_file
    if not full_path.is_file():
        raise NotPrepared("no_file", "archivo no existe en la copia")
    recommended = techniques_for(row)
    if not recommended:
        raise NotPrepared("no_technique")
    # Con cualquier estrategia se procesan los mismos métodos
    techniques = candidates_to_request(cfg.strategy, recommended)

    original_path = cfg.projects_dir / project / rel_file
    original = ast.analyze_method(str(original_path), start_line)
    if original is None:
        raise NotPrepared("not_found", "método no localizado en el proyecto original")
    enclosing = original.get("enclosing_class")
    signature = original["method_signature"]
    base = ast.analyze_method_by_signature(
        str(full_path), f"{enclosing}.{signature}" if enclosing else signature)
    if base is None:
        raise NotPrepared("not_found", f"método no localizado en la copia: {signature}")

    file = JavaFile.read(full_path)
    # Distinto si el proyecto ha cambiado desde que se creó la copia o si la copia ya tiene
    # refactorizado ese método. Los finales de línea no cuentan.
    if JavaFile.read(original_path).source_of(original) != file.source_of(base):
        print(f"[AVISO] {full_path}: {signature} no es igual que en {original_path}; se "
              f"refactoriza la versión de la copia. Usa --fresh o --run-id para partir de "
              f"copias nuevas.")
    return Method(project, work_path, rel_file, start_line, techniques, recommended, base, file)


# ---------------------------------------------------------------------------
# Generar, evaluar, reintentar y decidir
# ---------------------------------------------------------------------------

class Loop:
    """Una ejecución del bucle: configuración, LLM, log y recuento de resultados."""

    def __init__(self, cfg: config.Config, client, log: run_log.RunLog):
        self.cfg = cfg
        self.log = log
        self.stats = Counter()
        self._stats_lock = threading.Lock()
        self.generator = (BatchCalls if cfg.mode == "batch" else SingleCalls)(client, cfg, log)
        # Último intento individual de lo que un lote no consigue
        self.fallback = SingleCalls(client, cfg, log, origin="stream_fallback") \
            if cfg.mode == "batch" and cfg.stream_fallback else None
        # Con `combined`, REFACTOR_MAX_STEPS es el límite de transformaciones de una petición
        self.max_steps = 1 if cfg.strategy == "combined" else cfg.max_steps

    def generate(self, methods: list[Method]) -> list[Outcome]:
        """Pide y mide los refactors de un grupo de métodos.

        No depende de lo que se haya aplicado a otros métodos ni toca la copia de trabajo,
        así que varios grupos se pueden generar a la vez en hilos distintos.
        """
        outcomes = pending = [Outcome.first(m) for m in methods]
        self._generate_step(pending)
        for _ in range(self.max_steps - 1):
            pending = [o.following for o in pending if self._continue(o)]
            if not pending:
                break
            self._generate_step(pending)
        return outcomes

    def _generate_step(self, outcomes: list[Outcome]) -> None:
        """Pide y mide los candidatos de un paso de cada método, con sus reintentos."""
        rejected = self._round(self.generator, outcomes, {i: Request(o.method, o.method.techniques)
                                                          for i, o in enumerate(outcomes)})
        for _ in range(self.cfg.retries):
            if not rejected:
                break
            self._count("reintentos")
            rejected = self._round(self.generator, outcomes, rejected)
        if self.fallback:
            self._round(self.fallback, outcomes, {i: Request(o.method, tuple(o.failed))
                                                  for i, o in enumerate(outcomes) if o.failed})

    def _continue(self, outcome: Outcome) -> bool:
        """Prepara el paso siguiente de un método, si hace falta y se puede.

        Hace falta si el mejor candidato mejora el método pero deja código, en él o en los
        métodos extraídos, con CC > CC_THRESHOLD. Sigue con el de más CC para el que el
        clasificador recomiende alguna técnica con sus métricas de ahora.
        """
        best, score, _allowed = self._select(outcome)
        if best is None or score <= 0:
            return False
        method, own = outcome.method, outcome.own | set(best["helpers"])
        measured = ast.analyze_source(best["file"].text)
        complex_ones = [m for m in measured if candidates.method_id(m) in own
                        and int(m["cognitive_complexity"]) > self.cfg.cc_threshold
                        and candidates.find_method(measured, candidates.method_id(m))]
        for m in sorted(complex_ones, key=lambda m: -int(m["cognitive_complexity"])):
            recommended = techniques_for(classify_from_metrics(m))
            if recommended:
                outcome.continues = best
                outcome.following = Outcome(
                    Method(method.project, method.work_path, method.file, method.start_line,
                           candidates_to_request(self.cfg.strategy, recommended), recommended, m,
                           best["file"], method.step + 1, method.where["signature"]),
                    outcome.base_cyclo, outcome.total_with(best), own)
                return True
        return False

    def _round(self, generator, outcomes: list[Outcome], requests: dict[int, Request]) -> dict[int, Request]:
        """Pide al LLM lo que falta y lo evalúa. Actualiza `outcomes` y devuelve lo que se
        puede reintentar: las técnicas rechazadas, con su error. Las que se han quedado sin
        respuesta no, porque el generador ya ha repetido la petición."""
        if not requests:
            return {}
        answers = generator.generate(list(requests.values()))
        retry = {}
        for position, (i, request) in enumerate(requests.items()):
            outcome = outcomes[i]
            unanswered = answers.unanswered.get(position, {})
            rejected = self._evaluate(outcome, request, answers.proposals.get(position, []), unanswered)
            outcome.answered = outcome.answered or len(unanswered) < len(request.techniques)
            outcome.failed = {**{t: e for t, e in outcome.failed.items() if t not in request.techniques},
                              **unanswered, **rejected}
            if rejected:
                retry[i] = Request(outcome.method, tuple(rejected), rejected)
        return retry

    def _evaluate(self, outcome: Outcome, request: Request, proposals: list,
                  unanswered: dict[str, str]) -> dict[str, str]:
        """Mide las propuestas de un método. Devuelve {técnica: error} con las que no dan
        ningún candidato válido."""
        method, errors, solved = outcome.method, {}, set()
        for p in proposals:
            declared = {} if p.declared is None else {"declared_technique": p.declared}
            entry = {**method.where, "technique": p.technique, **declared, "origin": p.origin}
            if p.technique not in request.techniques:
                self.log.rejected(**entry, reason=f"técnica '{p.technique}' no permitida")
                continue
            self._count("candidatos")
            try:
                file, measured = candidates.insert(method.original, candidates.method_id(method.base),
                                                   p.main_method, p.new_methods)
            except InvalidCandidate as e:
                errors[p.technique] = str(e)
                self.log.rejected(**entry, reason=str(e))
                continue
            solved.add(p.technique)
            outcome.candidates.append({"technique": p.technique, "origin": p.origin,
                                       "declared": declared, "tokens": p.tokens, "code": p.main_method,
                                       "new_methods": p.new_methods, "file": file, **measured})
        for technique in request.techniques:
            if technique not in solved | errors.keys() | unanswered.keys():
                errors[technique] = "el LLM no devolvió ningún refactor con esta técnica"
                self.log.rejected(**method.where, technique=technique,
                                  origin="batch_retry" if request.errors else "batch",
                                  reason=errors[technique])
        return {t: errors[t] for t in request.techniques if t in errors and t not in solved}

    def _decide(self, outcome: Outcome) -> str:
        """Elige el mejor candidato por score, lo aplica si compensa y registra la decisión."""
        method = outcome.method
        status, fields = self._choose(outcome)
        if self.cfg.strategy != "recommended":
            fields["recommended"] = list(method.recommended)
        self.log.decision(**method.where, status=status, base_cc=method.cc,
                          base_cyclo=method.cyclo, **fields)
        self._count(status)
        return status

    def _drop_outdated(self, outcome: Outcome) -> None:
        """Descarta los candidatos que ya no se pueden aplicar.

        Se midieron con el fichero de partida. Si después se ha refactorizado otro método del
        mismo fichero, puede haber añadido, por ejemplo, un método con el mismo nombre.
        """
        method = outcome.method
        current = JavaFile.read(method.work_path / method.file)
        if current == method.original:
            return
        valid = []
        for c in outcome.candidates:
            try:
                candidates.insert(current, candidates.method_id(method.base), c["code"], c["new_methods"])
                valid.append(c)
            except InvalidCandidate as e:
                outcome.failed[c["technique"]] = str(e)
                self.log.rejected(**method.where, technique=c["technique"], **c["declared"],
                                  origin=c["origin"], reason=f"tras refactorizar otro método del fichero: {e}")
        outcome.candidates = valid

    def _select(self, outcome: Outcome) -> tuple[dict | None, float, list[dict]]:
        """Mejor candidato de un paso, su score y todos los candidatos entre los que se elige.

        Quedan fuera los que superan REFACTOR_MAX_CYCLO_DELTA_PCT (0 = sin límite), que se
        mide sobre todo el código del método y frente al original.
        """
        method, limit = outcome.method, self.cfg.max_cyclo_delta_pct
        reference = max(1, outcome.base_cyclo)
        allowed = [c for c in outcome.candidates if limit <= 0
                   or (outcome.total_with(c)["cyclo"] - reference) / reference * 100 <= limit]
        rng = scoring.method_rng(self.cfg.seed, (method.project, method.file, method.start_line))
        best, score = scoring.select_best(allowed, method.cc, method.cyclo, self.cfg.cyclo_penalty, rng)
        return best, score, allowed

    def _choose(self, outcome: Outcome) -> tuple[str, dict]:
        """Estado final del método y los demás campos de su decisión."""
        method = outcome.method
        self._drop_outdated(outcome)
        if not outcome.candidates:
            reasons = " | ".join(dict.fromkeys(outcome.failed.values()))[:300]
            if not outcome.answered:
                return "llm_error", {"reason": f"el LLM no ha dado ninguna respuesta utilizable: {reasons}"}
            return "no_valid_candidate", {"reason": f"ninguna técnica dio un candidato válido: {reasons}"}

        best, score, allowed = self._select(outcome)
        if best is None:
            return "keep_original", {
                "decision": "keep_original",
                "reason": "todos los candidatos superan el límite de ciclomática (safety)"}
        if score <= 0:
            self._log_candidates(outcome, allowed, applied=None)
            return "keep_original", {
                "decision": "keep_original", "best_technique": best["technique"], "score": score,
                "reason": f"ninguna versión merece la pena (mejor score {score:.2f} <= 0)"}

        # Pasos siguientes, si se han generado a partir de este mismo candidato
        steps, last = [(outcome, best)], outcome
        while best is not None and best is last.continues:
            last = last.following
            best, step_score, _allowed = self._select(last)
            if step_score <= 0:
                best = None  # el último paso no mejora: solo queda en el log
            steps.append((last, best))
        applied, fields = self._apply(steps)
        for i, (step, chosen) in enumerate(steps):
            self._log_candidates(step, self._select(step)[2], applied=chosen if i < applied else None)
        if not applied:
            return "apply_failed", {"best_technique": steps[0][1]["technique"], "score": score,
                                    "reason": "no se pudo aplicar el cambio"}
        # La decisión no repite los campos candidate_* del candidato aplicado (es el de
        # kept=true); solo los resume como chosen_* (ver docs/log-schema.md).
        dry_run = self.log.dry_run
        return refactor_log.ACCEPTED_DRY_RUN if dry_run else refactor_log.ACCEPTED, {
            "decision": "kept(dry-run)" if dry_run else "kept+commit", **fields}

    def _log_candidates(self, outcome: Outcome, allowed: list[dict], applied: dict | None) -> None:
        """Registra los candidatos válidos de un paso con su score; `kept` solo es True en el
        que se aplica (en ninguno si el método se queda como estaba)."""
        method = outcome.method
        if 0 < len(allowed) < len(outcome.candidates):
            self.log.write(FILTER, **method.where, base_cc=method.cc, base_cyclo=method.cyclo,
                           discarded=[c["technique"] for c in outcome.candidates if c not in allowed],
                           reason=f"descartados candidatos con Δciclomática > {self.cfg.max_cyclo_delta_pct}%")
        for c in allowed:
            tokens = {"tokens": c["tokens"]} if c["tokens"] is not None else {}
            self.log.write(CANDIDATE, **method.where, technique=c["technique"], **c["declared"],
                           origin=c["origin"],
                           base_cc=method.cc, base_cyclo=method.cyclo,
                           candidate_cc=c["cc"], candidate_cyclo=c["cyclo"],
                           candidate_loc=c["loc"], candidate_invocations=c["invocations"],
                           main_cc=c["main_cc"], extracted_cc=c["extracted_cc"],
                           main_cyclo=c["main_cyclo"], extracted_cyclo=c["extracted_cyclo"],
                           new_method_count=c["new_method_count"], score=c["score"], **tokens,
                           valid=True, kept=(c is applied))

    def _apply(self, steps: list[tuple[Outcome, dict | None]]) -> tuple[int, dict]:
        """Escribe los refactors elegidos, uno sobre otro, y los commitea juntos (en un
        dry-run, solo comprueba que se puede).

        Devuelve cuántos se han aplicado y los campos de la decisión. Pueden ser menos de los
        elegidos si otro método del fichero ha cambiado mientras tanto y uno ya no cabe.
        """
        method = steps[0][0].method
        full_path = method.work_path / method.file
        file, done = JavaFile.read(full_path), []
        for step, best in steps:
            if best is None:
                break
            try:
                file, _measured = candidates.insert(file, candidates.method_id(step.method.base),
                                                    best["code"], best["new_methods"])
            except InvalidCandidate:
                break
            done.append((step, best))
        if not done:
            return 0, {}

        last, best = done[-1]
        total, own = last.total_with(best), last.own | set(best["helpers"])
        techniques = [c["technique"] for _step, c in done]
        fields = {
            "technique": techniques[0],
            **({"declared_technique": ", ".join(c["declared"]["declared_technique"] for _step, c in done)}
               if best["declared"] else {}),
            **({"steps": len(done), "techniques": techniques} if self.max_steps > 1 else {}),
            "chosen_cc": total["cc"], "chosen_cyclo": total["cyclo"], "chosen_loc": total["loc"],
            "chosen_invocations": total["invocations"],
            "chosen_max_cc": max(int(m["cognitive_complexity"]) for m in ast.analyze_source(file.text)
                                 if candidates.method_id(m) in own),
            "score": round(scoring.score(method.cc, method.cyclo, total["cc"], total["cyclo"],
                                         self.cfg.cyclo_penalty), 3)}
        if not self.log.dry_run:
            file.write(full_path)
            names = dict.fromkeys("baseline" if is_alternative(t) else t.removeprefix("refactor_")
                                  for t in techniques)
            workspace.git_commit(method.work_path, f"refactor: {'+'.join(names)} CC {method.cc}->{total['cc']} "
                                                   f"{method.file} {method.base['method_signature']}", method.file)
        return len(done), fields

    # --- Un proyecto ---------------------------------------------------------

    def run_project(self, project: str, work_path: Path, rows: list, progress: Progress) -> None:
        """Prepara los métodos pendientes de un proyecto, los agrupa y los procesa."""
        baseline = self._baseline_tests(project, work_path)
        groups = []
        for row in rows:
            try:
                method = prepare(self.cfg, project, work_path, row)
            except NotPrepared as e:
                self.log.decision(project=project, file=str(row["file"]),
                                  start_line=int(row["method_start_line"]), status=e.status,
                                  **({"reason": e.reason} if e.reason else {}))
                self._count(e.status)
                progress.update(e.status)
                continue
            if groups and self.generator.fits([*groups[-1], method]):
                groups[-1].append(method)
            else:
                groups.append([method])
        # Se decide siempre en el orden del dataset, sea cual sea el orden de las respuestas
        for outcomes in in_order(self.generate, groups, self.cfg.llm_concurrency):
            for outcome in outcomes:
                progress.update(self._decide(outcome), labeled=True)
        self._tests_after(project, work_path, baseline)

    def _count(self, name: str) -> None:
        with self._stats_lock:
            self.stats[name] += 1

    # --- Suite del proyecto (REFACTOR_RUN_TESTS) -----------------------------

    def _baseline_tests(self, project: str, work_path: Path) -> dict | None:
        """Suite del proyecto antes de refactorizar."""
        if self.cfg.run_tests == "never" or self.log.dry_run:
            return None
        tool = build_tool.detect(work_path)
        if tool and (self.cfg.run_tests == "always" or build_tool.has_tests(work_path)):
            print(f"[tests] baseline {project} ...")
            return run_tests_timed(tool)
        return None

    def _tests_after(self, project: str, work_path: Path, baseline: dict | None) -> None:
        """Repite la suite tras el pase del proyecto y registra los tiempos."""
        if baseline is None:
            return
        after = run_tests_timed(build_tool.detect(work_path))
        self.log.write(TESTS, project=project,
                       baseline_seconds=baseline["wall_seconds"], baseline_success=baseline["success"],
                       after_seconds=after["wall_seconds"], after_success=after["success"])
        print(f"[tests] {project}: baseline={baseline} after={after}")


def in_order(function, items: list, concurrency: int):
    """`function(item)` de cada elemento, en su orden, con `concurrency` llamadas a la vez.

    No se adelanta más de tres veces `concurrency` al primer resultado pendiente, para no
    perder mucho trabajo si se interrumpe la ejecución.
    """
    if concurrency == 1:
        yield from map(function, items)
        return
    executor = ThreadPoolExecutor(concurrency)
    pending = deque()
    try:
        for item in items:
            pending.append(executor.submit(function, item))
            if len(pending) == 3 * concurrency:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def run_tests_timed(tool: build_tool.BuildTool) -> dict:
    build_tool.clear_test_reports(tool.root)
    r = build_tool.run(tool.test_command(), tool.root, timeout=1800)
    results = build_tool.read_test_reports(tool.root)
    return {"tool": tool.name, "wall_seconds": round(r.seconds, 1),
            "success": r.ok and all(results.values())}


# ---------------------------------------------------------------------------
# Línea de comandos
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(description="Bucle de refactorización con LLM")
    parser.add_argument("--project", help="Proyecto concreto (carpeta en projects/)")
    parser.add_argument("--methods-file", type=Path,
                        help="CSV con los métodos que hay que procesar (project, file y "
                        "method_start_line), p. ej. el de sample_methods.py")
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

def prepare_workspaces(cfg: config.Config, work_dir: Path, projects: set[str] | None,
                       fresh: bool) -> dict[str, Path]:
    """Crea/reutiliza las copias de trabajo y limpia restos de ejecuciones interrumpidas."""
    pairs = workspace.ensure_workspace(str(cfg.projects_dir), str(work_dir), only=projects, fresh=fresh)
    for name, path in pairs:
        leftovers = workspace.clean_leftovers(path)
        if leftovers:
            print(f"[limpieza] {name}: se deshacen {len(leftovers)} cambios sin commitear de la "
                  f"copia (ejecución anterior interrumpida):\n  " + "\n  ".join(leftovers[:20])
                  + ("\n  ..." if len(leftovers) > 20 else ""))
    return dict(pairs)


def pending_rows(project: str, df: pd.DataFrame, done: set, limit_left: int | None,
                 progress: Progress) -> tuple[list, int]:
    """Filas pendientes de un proyecto (sin las ya resueltas al reanudar) y cupo gastado.

    `limit_left` es el cupo restante de --limit (None = sin límite) y solo lo gastan los
    métodos con alguna técnica, que son los que llaman al LLM.
    """
    pending = []
    used = 0
    for _, row in df.iterrows():
        if limit_left is not None and used >= limit_left:
            break
        if (project, str(row["file"]), int(row["method_start_line"])) in done:
            progress.update("reanudado", labeled=False, resumed=True)
            continue
        pending.append(row)
        used += bool(techniques_for(row))
    return pending, used


def main():
    args = parse_args()
    cfg = config.load()
    projects = set(args.project.split(",")) if args.project else None
    log = run_log.RunLog(Path(args.log) if args.log else refactor_log.log_path(cfg.data_dir, args.run_id),
                         dry_run=args.dry_run)
    resume_path = Path(args.resume) if args.resume else log.path
    work_dir = cfg.work_dir / args.run_id if args.run_id else cfg.work_dir
    reset = args.fresh and not args.dry_run  # un dry-run no borra resultados

    try:
        ast.check_requirements()
        dataset = load_classified(cfg.classified_dataset, projects, args.methods_file)
    except (ast.AnalyzerError, DatasetError) as e:
        sys.exit(f"ERROR: {e}")
    client = llm_client.LLMClient(cfg=cfg)
    if client.missing_required_key:
        sys.exit(f"ERROR: {client.base_url} necesita una clave y LLM_API_KEY no está definida "
                 f"en .env")
    if not client.api_key:
        print(f"[AVISO] LLM_API_KEY no está definida: las peticiones a {client.base_url} van "
              f"sin clave (correcto con un servidor local como Ollama)")

    print("Config:")
    print(f"  WORK_DIR={work_dir} CC_THRESHOLD={cfg.cc_threshold} "
          f"CYCLO_PENALTY={cfg.cyclo_penalty} MAX_CYCLO_DELTA_PCT={cfg.max_cyclo_delta_pct} "
          f"SEED={cfg.seed} REFACTOR_MAX_TOKENS={cfg.max_tokens} RUN_TESTS={cfg.run_tests}")
    print(f"  ESTRATEGIA={cfg.strategy} PASOS={cfg.max_steps} MODO={cfg.mode} LLM_CONCURRENCY={cfg.llm_concurrency}"
          + (f" BATCH_MAX_TOKENS={cfg.batch_max_tokens}" if cfg.mode == "batch" else ""))
    print(f"  LLM: {client.base_url}  model={client.model}  "
          f"reasoning_effort={client.reasoning_effort}")
    print(f"  LOG={log.path}")

    header = run_log.run_config(cfg, client, args.run_id, projects, args.limit, args.dry_run,
                                args.methods_file)
    if not args.dry_run and not args.force_resume:
        conflict = run_log.resume_conflict(resume_path, header, projects, args.fresh)
        if conflict:
            sys.exit(f"ERROR: {conflict}")

    if reset:
        refactor_log.forget(log.path, projects)
        print("[fresh] log reiniciado" + (f" para {args.project}" if projects else ""))

    # Panel de progreso en una consola aparte (si SHOW_TERMINAL=1). Los workers de
    # run_parallel se lanzan con --quiet, así que no abren su propio panel.
    if not args.quiet:
        progress_monitor.maybe_launch_terminal(cfg.data_dir, log.path)

    copies = prepare_workspaces(cfg, work_dir, projects, fresh=reset)
    log.write(RUN_CONFIG, **header)

    done = set() if args.fresh else run_log.settled_methods(resume_path)
    if done:
        print(f"[resume] {len(done)} métodos ya procesados; se reanudará desde ahí")

    loop = Loop(cfg, client, log)
    progress = Progress(len(dataset), int(labelled(dataset).sum()), quiet=args.quiet)
    left = args.limit or None
    for project, df in dataset.groupby("project", sort=True):
        if project not in copies:
            continue
        print(f"\n=== {project} ({len(df)} métodos) ===")
        rows, used = pending_rows(project, df, done, left, progress)
        loop.run_project(project, copies[project], rows, progress)
        if left is not None:
            left -= used
            if left <= 0:
                break

    progress.finish()
    print("\n--- Resumen ---")
    for name, count in sorted(loop.stats.items()):
        print(f"  {name}: {count}")
    print(f"Log: {log.path}")
    print("Para reanudar una ejecución interrumpida, vuelve a ejecutar el mismo comando "
          "(los métodos ya procesados se saltan).")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # Sin esperar a las peticiones al LLM que sigan abiertas en otros hilos
        print("\nInterrumpido. Para continuar, vuelve a ejecutar el mismo comando.", flush=True)
        os._exit(130)
