"""Precisión, recall y F1 por técnica de unas etiquetas frente a otras de referencia."""

import pandas as pd

from lib.techniques import TARGETS


def _scores(tp: int, fp: int, fn: int) -> dict:
    """Con denominador 0 el valor es 0, igual que en scikit-learn."""
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * tp / (2 * tp + fp + fn) if tp else 0.0
    return {"precision": precision, "recall": recall, "f1": f1}


def compare(reference: pd.DataFrame, predicted: pd.DataFrame) -> pd.DataFrame:
    """Una fila por técnica, más `micro` (todas las etiquetas juntas) y `macro` (media).

    Columnas: `reference` y `predicted` (nº de métodos con la etiqueta), `precision`,
    `recall` y `f1`. Las dos tablas deben tener las mismas filas en el mismo orden.
    """
    rows = {}
    total = [0, 0, 0]
    for t in TARGETS:
        expected = reference[t].fillna(0).astype(int).to_numpy() == 1
        given = predicted[t].fillna(0).astype(int).to_numpy() == 1
        counts = [int((expected & given).sum()), int((~expected & given).sum()),
                  int((expected & ~given).sum())]
        total = [a + b for a, b in zip(total, counts)]
        rows[t.removeprefix("refactor_")] = {"reference": int(expected.sum()),
                                             "predicted": int(given.sum()), **_scores(*counts)}
    macro = {m: sum(r[m] for r in rows.values()) / len(rows) for m in ("precision", "recall", "f1")}
    support = {"reference": total[0] + total[2], "predicted": total[0] + total[1]}
    rows["micro"] = {**support, **_scores(*total)}
    rows["macro"] = {**support, **macro}
    return pd.DataFrame.from_dict(rows, orient="index")


def exact_match(reference: pd.DataFrame, predicted: pd.DataFrame) -> float:
    """% de métodos con las cinco etiquetas iguales."""
    same = (reference[TARGETS].fillna(0).astype(int).to_numpy()
            == predicted[TARGETS].fillna(0).astype(int).to_numpy())
    return 100.0 * same.all(axis=1).mean() if len(same) else 0.0
