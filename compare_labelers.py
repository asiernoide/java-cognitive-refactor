"""
Compara los recomendadores de técnicas con el etiquetado original: precisión, recall y F1.

El CSV de referencia tiene una fila por método con sus métricas, las etiquetas originales
(`refactor_*`) y, si las hay, las predicciones de la primera versión del recomendador
(`refactor_*_metrics`). Se comparan sobre las mismas filas:

- el recomendador actual (`metrics_classifier.py`), que se aplica aquí a las métricas del CSV;
- la primera versión, si el CSV trae sus predicciones;
- con --random-forest, un Random Forest entrenado con las etiquetas originales. En ese caso
  todos se evalúan solo sobre los métodos de test, que el Random Forest no ha visto.

Uso:
    python compare_labelers.py data/reference/original_labels_989.csv [--random-forest]
                               [--test-size 0.25] [--seed 42] [--format text|csv|latex] [--out F]
"""

import argparse
import sys
from pathlib import Path

import pandas as pd

from lib import label_metrics, refactor_log
from lib.techniques import TARGETS
from metrics_classifier import classify_from_metrics

_NOT_FEATURES = {"method_start_line", "method_end_line"}


def recommend(df: pd.DataFrame) -> pd.DataFrame:
    """Etiquetas del recomendador actual para cada fila."""
    return df.apply(classify_from_metrics, axis=1, result_type="expand")


def first_version(df: pd.DataFrame) -> pd.DataFrame | None:
    """Predicciones guardadas de la primera versión del recomendador, si están en el CSV."""
    columns = {f"{t}_metrics": t for t in TARGETS}
    return df[list(columns)].rename(columns=columns) if set(columns) <= set(df.columns) else None


def features(df: pd.DataFrame) -> pd.DataFrame:
    """Métricas numéricas del método (ni identificadores ni etiquetas)."""
    names = [c for c in df.select_dtypes("number").columns
             if c not in _NOT_FEATURES and not c.startswith("refactor_")]
    return df[names].fillna(0)


def random_forest(df: pd.DataFrame, test_size: float, seed: int) -> pd.DataFrame:
    """Entrena con una parte y devuelve las predicciones para el resto (índice = filas de test)."""
    try:
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.model_selection import train_test_split
        from sklearn.multioutput import MultiOutputClassifier
    except ImportError:
        sys.exit("ERROR: --random-forest necesita scikit-learn: pip install -r requirements.txt")
    x, y = features(df), df[TARGETS].fillna(0).astype(int)
    x_train, x_test, y_train, _ = train_test_split(x, y, test_size=test_size, random_state=seed)
    model = MultiOutputClassifier(RandomForestClassifier(
        n_estimators=300, class_weight="balanced_subsample", random_state=seed, n_jobs=-1))
    model.fit(x_train, y_train)
    return pd.DataFrame(model.predict(x_test), columns=TARGETS, index=x_test.index)


def report(df: pd.DataFrame, predictions: dict[str, pd.DataFrame], fmt: str = "text") -> str:
    """Tabla con P, R y F1 de cada recomendador por técnica."""
    columns, table = ["Etiquetas originales"], {}
    for name, predicted in predictions.items():
        scores = label_metrics.compare(df.loc[predicted.index, TARGETS], predicted)
        columns += [f"{name}: etiquetas", "P (%)", "R (%)", "F1 (%)"]
        for technique, row in scores.iterrows():
            cells = table.setdefault(technique, [technique, int(row["reference"])])
            cells += [int(row["predicted"]), *(100.0 * float(row[m]) for m in ("precision", "recall", "f1"))]
    exact = ["métodos con las 5 etiquetas iguales (%)", None]
    for predicted in predictions.values():
        exact += [None, None, None, label_metrics.exact_match(df.loc[predicted.index], predicted)]
    return refactor_log.render_table(columns, [*table.values(), exact], fmt)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Precisión, recall y F1 de los recomendadores frente al etiquetado original")
    parser.add_argument("reference", type=Path, help="CSV con métricas y etiquetas originales")
    parser.add_argument("--random-forest", action="store_true",
                        help="Añade un Random Forest y evalúa todos sobre sus métodos de test")
    parser.add_argument("--test-size", type=float, default=0.25, help="Parte de test (def. 0.25)")
    parser.add_argument("--seed", type=int, default=42, help="Semilla del reparto y del modelo")
    parser.add_argument("--format", choices=("text", "csv", "latex"), default="text")
    parser.add_argument("--out", type=Path, help="Fichero de salida (def: salida estándar)")
    args = parser.parse_args(argv)

    df = pd.read_csv(args.reference)
    missing = [t for t in TARGETS if t not in df.columns]
    if missing:
        sys.exit(f"ERROR: a {args.reference} le faltan las etiquetas originales: {', '.join(missing)}")
    predictions = {"Recomendador": recommend(df)}
    old = first_version(df)
    if old is not None:
        predictions = {"Primera versión": old, **predictions}
    rows = df.index
    if args.random_forest:
        forest = random_forest(df, args.test_size, args.seed)
        rows = forest.index
        predictions = {**{name: p.loc[rows] for name, p in predictions.items()}, "Random Forest": forest}
    print(f"{len(rows)} métodos evaluados de {len(df)}", file=sys.stderr)
    refactor_log.write_output(report(df, predictions, args.format), args.out)


if __name__ == "__main__":
    main()
