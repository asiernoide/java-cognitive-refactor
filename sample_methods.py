"""
Elige una muestra fija de métodos para repetir ejecuciones sobre exactamente los mismos.

La muestra es estratificada: cada combinación de proyecto y técnicas recomendadas está
representada en proporción a su tamaño. Solo entran métodos con alguna técnica, que son los
que llegan al LLM. Con la misma semilla y el mismo dataset sale siempre la misma muestra.

Uso:
    python sample_methods.py --size 60 [--seed 42] [--project P] [--out data/sample.csv]
    python refactor_loop.py --run-id muestra_1 --methods-file data/sample.csv
"""

import argparse
import sys
from pathlib import Path

import pandas as pd

from lib import config
from lib.dataset import KEY, DatasetError, labelled, load_classified
from lib.techniques import TARGETS


def technique_set(row: pd.Series) -> str:
    """Técnicas recomendadas de un método, p. ej. `extract_method+lambda_map`."""
    return "+".join(t.removeprefix("refactor_") for t in TARGETS if row[t] == 1)


def allocate(sizes: pd.Series, total: int) -> pd.Series:
    """Reparte `total` entre los estratos en proporción a su tamaño (restos mayores)."""
    exact = sizes * total / sizes.sum()
    chosen = exact.astype(int)
    remainder = (exact - chosen).sort_values(ascending=False, kind="stable")
    chosen[remainder.index[:total - chosen.sum()]] += 1
    return chosen


def sample(dataset: pd.DataFrame, size: int, seed: int) -> pd.DataFrame:
    """Muestra estratificada por proyecto y técnicas, en el orden del dataset."""
    methods = dataset[labelled(dataset)].drop_duplicates(KEY)
    methods = methods.assign(techniques=methods.apply(technique_set, axis=1))
    if size >= len(methods):
        return methods
    strata = methods.groupby(["project", "techniques"], sort=True)
    chosen = allocate(strata.size(), size)
    parts = [group.sort_values(KEY).sample(chosen[key], random_state=seed) for key, group in strata]
    return pd.concat(parts).sort_index()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Muestra estratificada y fija de métodos")
    parser.add_argument("--size", type=int, required=True, help="Número de métodos")
    parser.add_argument("--seed", type=int, default=42, help="Semilla (def. 42)")
    parser.add_argument("--project", help="Solo estos proyectos (separados por comas)")
    parser.add_argument("--out", type=Path, help="CSV de salida (def: DATA_DIR/sample.csv)")
    args = parser.parse_args(argv)
    if args.size < 1:
        parser.error("--size debe ser mayor que 0")

    cfg = config.load()
    try:
        dataset = load_classified(cfg.classified_dataset,
                                  set(args.project.split(",")) if args.project else None)
    except DatasetError as e:
        sys.exit(f"ERROR: {e}")
    chosen = sample(dataset, args.size, args.seed)
    if chosen.empty:
        sys.exit("ERROR: no hay métodos con técnicas recomendadas")
    out = args.out or cfg.data_dir / "sample.csv"
    columns = [*KEY, *(c for c in ("method_signature", "cognitive_complexity") if c in chosen), "techniques"]
    chosen[columns].to_csv(out, index=False)

    everything = dataset[labelled(dataset)]
    print(f"{len(chosen)} de {len(everything)} métodos con técnica -> {out}\n")
    table = pd.DataFrame({
        "muestra": pd.concat([chosen["project"].value_counts(), chosen[TARGETS].sum()]),
        "total": pd.concat([everything["project"].value_counts(), everything[TARGETS].sum()])})
    print(table.fillna(0).astype(int).to_string())


if __name__ == "__main__":
    main()
