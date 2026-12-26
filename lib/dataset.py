"""Lectura del dataset clasificado y selección de una muestra fija de métodos."""

from pathlib import Path

import pandas as pd

from lib.techniques import TARGETS

KEY = ["project", "file", "method_start_line"]


class DatasetError(RuntimeError):
    """El dataset clasificado o la lista de métodos no sirven; el mensaje dice por qué."""


def load_classified(path: Path, projects: set[str] | None = None,
                    methods_file: Path | None = None) -> pd.DataFrame:
    """Dataset clasificado, solo con los proyectos y los métodos elegidos.

    `methods_file` es un CSV con las columnas project, file y method_start_line (las demás se
    ignoran). Todos sus métodos tienen que estar en el dataset: si no, dos ejecuciones con la
    misma lista procesarían métodos distintos sin que se notara.
    """
    if not path.is_file():
        raise DatasetError(f"no existe el dataset clasificado {path}. Ejecuta main.py, "
                           f"data/aggregate_method_data.py y metrics_classifier.py")
    dataset = pd.read_csv(path)
    if methods_file is not None:
        dataset = _only_methods(dataset, methods_file)
    return dataset if projects is None else dataset[dataset["project"].isin(projects)]


def _only_methods(dataset: pd.DataFrame, methods_file: Path) -> pd.DataFrame:
    if not methods_file.is_file():
        raise DatasetError(f"no existe la lista de métodos {methods_file}")
    sample = pd.read_csv(methods_file)
    missing = [c for c in KEY if c not in sample.columns]
    if missing:
        raise DatasetError(f"a {methods_file} le faltan las columnas {', '.join(missing)}")
    wanted = set(sample[KEY].itertuples(index=False, name=None))
    keys = pd.Series(list(dataset[KEY].itertuples(index=False, name=None)), index=dataset.index)
    unknown = sorted(wanted - set(keys))
    if unknown:
        project, file, line = unknown[0]
        raise DatasetError(f"{len(unknown)} métodos de {methods_file} no están en el dataset (el "
                           f"primero, {project}/{file}:{line}). ¿Se ha vuelto a generar?")
    return dataset[keys.isin(wanted)]


def labelled(dataset: pd.DataFrame) -> pd.Series:
    """Qué métodos tienen alguna técnica recomendada."""
    return dataset[TARGETS].fillna(0).sum(axis=1) > 0
