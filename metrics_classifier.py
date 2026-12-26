"""
Clasificador de oportunidades de refactorizacion basado UNICAMENTE en las
metricas estructurales del CSV (sin leer codigo fuente).

Uso:
    python metrics_classifier.py

Entrada:  DATA_DIR/aggregated_method_data.csv (con columna `project`)
Salida:   CLASSIFIED_DATASET (por defecto
          analysis/output/aggregated_method_data_metrics_labels.csv), con las
          recomendaciones en las 5 columnas refactor_* (1/0), que es lo que
          consume refactor_loop.py
"""

import pandas as pd

from lib import config, label_metrics
from lib.techniques import TARGETS


def extract_method_conditions(row: pd.Series) -> dict[str, bool]:
    """Condiciones de la heuristica compuesta de Extract Method y si se cumplen."""
    return {
        "método largo": row["loc"] >= 80 and row["statement_count"] >= 40,
        "muchas ramas": row["branch_count"] >= 8,
        "ifs muy anidados": row["nested_if_chains_with_else"] >= 2 or row["max_if_nesting"] >= 3,
        "varios foreach": row["foreach_count"] >= 2 and row["statement_count"] >= 20,
    }


def extract_method_score(row: pd.Series) -> int:
    """Heuristica compuesta de Extract Method: nº de condiciones cumplidas (0-4)."""
    return sum(map(bool, extract_method_conditions(row).values()))


def classify_from_metrics(row: pd.Series) -> dict[str, int]:
    """
    Reglas deterministicas basadas en las metricas del CSV.

    Cada tecnica recibe una puntuacion:
      - 3 puntos: patrones directos (collapse, map, filter_map, reduce)
      - 2 puntos: heuristica compuesta (extract_method)

    Se seleccionan las 2 tecnicas con mayor puntuacion (maximo 2 labels = 1);
    en caso de empate se prioriza la de mayor valor de su metrica de activacion.
    """
    scores: dict[str, int] = {}
    track: dict[str, int] = {}

    # ── Collapse ifs (&&) ──
    # nested_if_chains > 0 indica cadenas de if anidados sin else colapsables
    if row["nested_if_chains"] > 0:
        scores["refactor_collapse_ifs_with_and"] = 3
        track["refactor_collapse_ifs_with_and"] = int(row["nested_if_chains"])

    # ── Lambda Map ──
    # map_candidate_loops > 0: foreach con una unica sentencia simple que no acumula
    if row["map_candidate_loops"] > 0:
        scores["refactor_lambda_map"] = 3
        track["refactor_lambda_map"] = int(row["map_candidate_loops"])

    # ── Lambda Filter + Map ──
    if row["filter_map_candidate_loops"] > 0:
        scores["refactor_lambda_filter_map"] = 3
        track["refactor_lambda_filter_map"] = int(row["filter_map_candidate_loops"])

    # ── Lambda Reduce ──
    # reduce_candidate_loops > 0: foreach con acumulacion y a lo sumo un if de guarda
    if row["reduce_candidate_loops"] > 0:
        scores["refactor_lambda_reduce"] = 3
        track["refactor_lambda_reduce"] = int(row["reduce_candidate_loops"])

    # ── Extract Method ──
    conditions_met = extract_method_score(row)
    if conditions_met >= 2:
        scores["refactor_extract_method"] = 2
        track["refactor_extract_method"] = conditions_met

    # ── Seleccionar top 2: puntuacion desc; empate -> mayor metrica de activacion ──
    # (y si tambien empata, el orden en que se han evaluado las reglas)
    chosen = sorted(scores, key=lambda t: (-scores[t], -track[t]))[:2]

    return {t: 1 if t in chosen else 0 for t in TARGETS}


def print_comparison(reference: pd.DataFrame, preds: pd.DataFrame) -> None:
    """P, R y F1 de las recomendaciones frente a unas etiquetas de referencia."""
    print(f"\n{'Técnica':<24} {'Referencia':>10} {'Script':>8} {'Precisión':>10} {'Recall':>8} {'F1':>7}")
    print("-" * 72)
    for name, row in label_metrics.compare(reference, preds).iterrows():
        print(f"{name:<24} {row['reference']:>10.0f} {row['predicted']:>8.0f} "
              f"{row['precision']:>10.1%} {row['recall']:>8.1%} {row['f1']:>7.1%}")
    print(f"\nMétodos con las 5 etiquetas iguales: {label_metrics.exact_match(reference, preds):.1f}%")


def main() -> None:
    cfg = config.load()
    df = pd.read_csv(cfg.data_dir / "aggregated_method_data.csv")

    # Etiquetas de referencia (si el agregado ya las trae) para la comparativa.
    reference = df[TARGETS].copy() if all(t in df.columns for t in TARGETS) else None

    # Aplicar el clasificador a cada fila y escribir las recomendaciones como refactor_*
    preds = df.apply(classify_from_metrics, axis=1, result_type="expand")
    for t in TARGETS:
        df[t] = preds[t]

    cfg.classified_dataset.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(cfg.classified_dataset, index=False)
    print(f"CSV guardado: {cfg.classified_dataset}")
    if reference is not None:
        print_comparison(reference, preds)


if __name__ == "__main__":
    main()
