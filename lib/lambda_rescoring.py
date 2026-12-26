"""
Re-puntúa con varios λ los candidatos de UN log, sin llamar al LLM.

Comparar λ con un log por λ mezcla el efecto de λ con lo que cambie entre
ejecuciones (salidas del LLM, errores de API, métodos reprocesados). Aquí se toman
los candidatos válidos de un solo log, se vuelve a aplicar la regla de selección
del bucle (`lib/scoring.py`: S = ΔCC − λ·max(0, ΔCyclo), se acepta si S > 0) con
cada λ, y se calculan las métricas sobre bases fijas del dataset clasificado:

    todos      todos los métodos del dataset (los que superan el umbral de detección)
    elegibles  los que tienen al menos una técnica recomendada (columnas refactor_*)
    aceptados  los que se refactorizan con ese λ (es la única base que cambia con λ)

Un método no aceptado conserva su CC original; uno aceptado pasa a la CC del
candidato aplicado. El log y el dataset deben venir del mismo análisis (mismas
claves proyecto, fichero y línea de inicio).

Con `--observed λ=LOG` compara además, método a método, la decisión re-puntuada
con la de otra ejecución hecha con ese λ.

Uso:
    python -m lib.lambda_rescoring --log data/refactor_log_lambda_0.jsonl
        [--dataset analysis/output/aggregated_method_data_metrics_labels.csv]
        [--lambdas 0,0.5,1,2] [--observed 0.5=data/refactor_log_lambda_05.jsonl ...]
        [--seed 42] [--cc-threshold 15] [--format text|csv|latex] [--out FICHERO]
"""

import argparse
from pathlib import Path

import pandas as pd

from lib import config, refactor_log, scoring
from lib.refactor_log import CANDIDATE, method_key

DEFAULT_LAMBDAS = (0.0, 0.5, 1.0, 2.0)

Key = tuple[str, str, int]


# ---------------------------------------------------------------------------
# Entradas
# ---------------------------------------------------------------------------

def method_candidates(entries: list[dict]) -> dict[Key, dict]:
    """Candidatos válidos por método: {clave: {base_cc, base_cyclo, candidates}}.

    Si una pareja (método, técnica) aparece varias veces (método reprocesado), vale
    la última, como en la decisión final del log.
    """
    methods: dict[Key, dict] = {}
    for e in entries:
        key = method_key(e)
        if key is None or refactor_log.event_of(e) != CANDIDATE or e.get("valid") is not True:
            continue
        if e.get("step", 1) > 1:
            continue  # parte del código que dejó el paso anterior, que con otro λ sería otro
        m = methods.setdefault(key, {"candidates": {}})
        m["base_cc"] = int(e["base_cc"])
        m["base_cyclo"] = int(e["base_cyclo"])
        m["candidates"][e["technique"]] = {"technique": e["technique"],
                                           "cc": int(e["candidate_cc"]),
                                           "cyclo": int(e["candidate_cyclo"])}
    return methods


def load_dataset(path: Path) -> pd.DataFrame:
    """Dataset clasificado con la clave del log y si el método es elegible."""
    df = pd.read_csv(path)
    techniques = [c for c in df.columns if c.startswith("refactor_")]
    if not techniques:
        raise ValueError(f"{path}: no tiene columnas refactor_* (¿es el dataset clasificado?)")
    df = df.drop_duplicates(subset=["project", "file", "method_start_line"])
    df["key"] = list(zip(df["project"], df["file"].astype(str), df["method_start_line"].astype(int)))
    df["eligible"] = df[techniques].fillna(0).astype(int).sum(axis=1) > 0
    return df


def observed_decisions(entries: list[dict]) -> dict[Key, str | None]:
    """Técnica aplicada por método en un log (None si el método no se refactorizó)."""
    return {key: (d.get("technique") if d.get("status") == refactor_log.ACCEPTED else None)
            for key, d in refactor_log.final_decisions(entries).items()}


# ---------------------------------------------------------------------------
# Re-puntuación
# ---------------------------------------------------------------------------

def rescore(methods: dict[Key, dict], penalty: float, seed: int = 42) -> dict[Key, dict]:
    """Candidato aceptado por método con el λ dado (solo los métodos aceptados).

    Los empates se deshacen como en el bucle: con un generador que depende de `seed` y del
    método, así que el resultado es reproducible.
    """
    accepted = {}
    for key in sorted(methods):
        m = methods[key]
        candidates = [dict(c) for c in m["candidates"].values()]
        best, s = scoring.select_best(candidates, m["base_cc"], m["base_cyclo"], penalty,
                                    scoring.method_rng(seed, key))
        if best is not None and s > 0:
            # Técnicas empatadas con la elegida (mismo S y misma ciclomática): entre
            # ellas decide el azar, así que cualquiera es una decisión equivalente.
            tied = {c["technique"] for c in candidates
                    if c["score"] == best["score"] and c["cyclo"] == best["cyclo"]}
            accepted[key] = {**best, "base_cc": m["base_cc"], "base_cyclo": m["base_cyclo"],
                             "tied": tied}
    return accepted


def decisions_for(entries: list[dict], penalty: float, seed: int = 42) -> dict[Key, str]:
    """Técnica aceptada por método al re-puntuar `entries` con λ = `penalty`."""
    return {k: c["technique"] for k, c in rescore(method_candidates(entries), penalty, seed).items()}


def _pct(part: int, whole: int) -> float | None:
    return 100.0 * part / whole if whole else None


def _mean(values: list[int]) -> float | None:
    return sum(values) / len(values) if values else None


def _compare(accepted: dict[Key, dict], seen: dict[Key, str | None], keys: list[Key]) -> dict:
    """Decisiones re-puntuadas frente a las de una ejecución, sobre los elegibles.

    Una técnica distinta pero empatada con la elegida cuenta como la misma decisión.
    """
    same_outcome = same_decision = 0
    for k in keys:
        mine = accepted.get(k)
        theirs = seen.get(k)
        if (mine is None) == (theirs is None):
            same_outcome += 1
            if mine is None or theirs in mine["tied"]:
                same_decision += 1
    return {
        "observed_accepted": sum(1 for k in keys if seen.get(k)),
        "observed_same_outcome": same_outcome,
        "observed_same_decision": same_decision,
        "observed_same_decision_pct": _pct(same_decision, len(keys)),
    }


def evaluate(entries: list[dict], dataset: pd.DataFrame, lambdas, cc_threshold: int = 15,
             seed: int = 42, observed: dict[float, list[dict]] | None = None) -> list[dict]:
    """Métricas de cada λ sobre las bases fijas (una entrada por λ, en orden)."""
    entries = refactor_log.without_dry_runs(entries)
    methods = method_candidates(entries)
    cc = dict(zip(dataset["key"], dataset["cognitive_complexity"].astype(int)))
    eligible = set(dataset.loc[dataset["eligible"], "key"])
    techniques = sorted({c["technique"] for m in methods.values() for c in m["candidates"].values()})
    observed = observed or {}
    results = []
    for penalty in lambdas:
        accepted = rescore(methods, penalty, seed)
        after = {k: accepted[k]["cc"] if k in accepted else v for k, v in cc.items()}
        d_cc = [c["base_cc"] - c["cc"] for c in accepted.values()]
        d_cyclo = [c["cyclo"] - c["base_cyclo"] for c in accepted.values()]
        resolved_accepted = sum(1 for c in accepted.values() if c["cc"] <= cc_threshold)
        resolved_all = sum(1 for v in after.values() if v <= cc_threshold)
        resolved_eligible = sum(1 for k in eligible if after[k] <= cc_threshold)
        cc_all_before, cc_all_after = sum(cc.values()), sum(after.values())
        cc_el_before = sum(cc[k] for k in eligible)
        cc_el_after = sum(after[k] for k in eligible)
        r = {
            "lambda": penalty,
            "methods_all": len(cc),
            "methods_eligible": len(eligible),
            "methods_with_candidates": len(methods),
            "valid_candidates": sum(len(m["candidates"]) for m in methods.values()),
            "accepted": len(accepted),
            "accepted_not_in_dataset": sum(1 for k in accepted if k not in cc),
            "accepted_cyclo_up": sum(1 for d in d_cyclo if d > 0),
            "accepted_mean_delta_cc": _mean(d_cc),
            "accepted_mean_delta_cyclo": _mean(d_cyclo),
            "accepted_sum_delta_cc": sum(d_cc),
            "resolved_accepted": resolved_accepted,
            "resolved_accepted_pct": _pct(resolved_accepted, len(accepted)),
            "resolved_eligible": resolved_eligible,
            "resolved_eligible_pct": _pct(resolved_eligible, len(eligible)),
            "resolved_all": resolved_all,
            "resolved_all_pct": _pct(resolved_all, len(cc)),
            "cc_all_before": cc_all_before,
            "cc_all_after": cc_all_after,
            "cc_all_reduction_pct": _pct(cc_all_before - cc_all_after, cc_all_before),
            "cc_eligible_reduction_pct": _pct(cc_el_before - cc_el_after, cc_el_before),
        }
        r["accepted_ties"] = sum(1 for c in accepted.values() if len(c["tied"]) > 1)
        for t in techniques:
            r[f"accepted_{t}"] = sum(1 for c in accepted.values() if c["technique"] == t)
        if penalty in observed:
            r.update(_compare(accepted, observed_decisions(
                refactor_log.without_dry_runs(observed[penalty])), sorted(eligible)))
        results.append(r)
    return results


# ---------------------------------------------------------------------------
# Informe
# ---------------------------------------------------------------------------

def report_rows(results: list[dict], cc_threshold: int) -> list[list]:
    t = cc_threshold
    rows = [
        ("methods_all", "Métodos (todos)"),
        ("methods_eligible", "Métodos elegibles (con técnica)"),
        ("methods_with_candidates", "Métodos con algún candidato válido"),
        ("valid_candidates", "Candidatos válidos (método, técnica)"),
        ("accepted", "Aceptados"),
        ("accepted_not_in_dataset", "Aceptados que no están en el dataset"),
        ("accepted_cyclo_up", "Aceptados con ΔCyclo > 0"),
        ("accepted_mean_delta_cc", "ΔCC medio de los aceptados"),
        ("accepted_mean_delta_cyclo", "ΔCyclo medio de los aceptados"),
        ("accepted_sum_delta_cc", "Σ ΔCC de los aceptados"),
        ("resolved_accepted", f"Aceptados con CC ≤ {t}"),
        ("resolved_accepted_pct", f"Aceptados con CC ≤ {t} (% de aceptados)"),
        ("resolved_eligible", f"Elegibles con CC ≤ {t} tras el bucle"),
        ("resolved_eligible_pct", f"Elegibles con CC ≤ {t} (% de elegibles)"),
        ("resolved_all", f"Todos con CC ≤ {t} tras el bucle"),
        ("resolved_all_pct", f"Todos con CC ≤ {t} (% de todos)"),
        ("cc_all_before", "Σ CC de todos, antes"),
        ("cc_all_after", "Σ CC de todos, después"),
        ("cc_all_reduction_pct", "Reducción de Σ CC de todos (%)"),
        ("cc_eligible_reduction_pct", "Reducción de Σ CC de los elegibles (%)"),
    ]
    techniques = sorted(k for k in results[0] if k.startswith("accepted_refactor_")) if results else []
    rows += [(k, "Aceptados: " + k.removeprefix("accepted_refactor_")) for k in techniques]
    rows += [
        ("accepted_ties", "Aceptados con empate exacto entre técnicas (decide el azar)"),
        ("observed_accepted", "Aceptados en la ejecución observada"),
        ("observed_same_outcome", "Elegibles con el mismo resultado (aceptado o no) que la observada"),
        ("observed_same_decision", "Elegibles con la misma decisión (empates incluidos)"),
        ("observed_same_decision_pct", "Misma decisión que la observada (% de elegibles)"),
    ]
    keys = set().union(*results) if results else set()
    return [[label] + [r.get(key) for r in results] for key, label in rows if key in keys]


def _parse_lambdas(text: str) -> list[float]:
    return [float(v) for v in text.split(",") if v.strip()]


def _parse_observed(items: list[str]) -> dict[float, Path]:
    observed = {}
    for item in items:
        value, sep, path = item.partition("=")
        if not sep:
            raise argparse.ArgumentTypeError(f"--observed espera λ=LOG, no {item!r}")
        observed[float(value)] = Path(path)
    return observed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Re-puntúa con varios λ los candidatos de un log, sobre bases fijas")
    parser.add_argument("--log", type=Path, required=True, help="Log con los candidatos")
    parser.add_argument("--dataset", type=Path, default=config.load().classified_dataset,
                        help="Dataset clasificado (def: el de CLASSIFIED_DATASET)")
    parser.add_argument("--lambdas", type=_parse_lambdas, default=list(DEFAULT_LAMBDAS),
                        help="Valores de λ separados por comas (def: 0,0.5,1,2)")
    parser.add_argument("--observed", nargs="*", default=[],
                        help="Ejecuciones con las que comparar, como λ=LOG")
    parser.add_argument("--seed", type=int, default=42, help="Semilla de los desempates")
    parser.add_argument("--cc-threshold", type=int, default=15)
    parser.add_argument("--format", choices=("text", "csv", "latex"), default="text")
    parser.add_argument("--out", type=Path, help="Fichero de salida (def: salida estándar)")
    args = parser.parse_args(argv)

    try:
        observed_paths = _parse_observed(args.observed)
    except argparse.ArgumentTypeError as e:
        parser.error(str(e))
    unknown = sorted(set(observed_paths) - set(args.lambdas))
    if unknown:
        parser.error(f"--observed con λ que no están en --lambdas: {unknown}")

    entries = refactor_log.read_log(args.log)
    dataset = load_dataset(args.dataset)
    observed = {lam: refactor_log.read_log(p) for lam, p in observed_paths.items()}
    results = evaluate(entries, dataset, args.lambdas, args.cc_threshold, args.seed, observed)
    columns = [f"λ={lam:g}" for lam in args.lambdas]
    refactor_log.write_output(
        refactor_log.render_table(columns, report_rows(results, args.cc_threshold), args.format),
        args.out)


if __name__ == "__main__":
    main()
