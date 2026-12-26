"""
Detección: escanea cada proyecto de PROJECTS_DIR y guarda en DATA_DIR los métodos con
complejidad cognitiva por encima de CC_THRESHOLD (final_methods_dataset_<proyecto>.csv) y
los ficheros que no se han podido analizar (scan_errors.csv).
"""

import os
import sys

import pandas as pd

import lib.ast_analyzer as ast
from lib import config


MAX_ERRORS_SHOWN = 10


def main():
    cfg = config.load()
    projects_dir, data_dir, cc_threshold = str(cfg.projects_dir), str(cfg.data_dir), cfg.cc_threshold
    try:
        ast.check_requirements()
    except ast.AnalyzerError as e:
        sys.exit(f"ERROR: {e}")

    # Descubrir proyectos en el directorio projects/
    if not os.path.isdir(projects_dir):
        print(f"ERROR: No se encontró el directorio '{projects_dir}'")
        return

    project_dirs = sorted(
        d for d in os.listdir(projects_dir)
        if os.path.isdir(os.path.join(projects_dir, d))
    )
    print(f"Proyectos encontrados: {len(project_dirs)}")
    for pd_name in project_dirs:
        print(f"  - {pd_name}")

    os.makedirs(data_dir, exist_ok=True)

    scan_errors = []
    failed = []
    for project_key in project_dirs:
        project_path = os.path.abspath(os.path.join(projects_dir, project_key))
        print(f"\n{'='*60}")
        print(f"  PROCESANDO: {project_key}")
        print(f"  Ruta: {project_path}")
        print(f"{'='*60}")

        # Detección local de métodos complejos (CC > umbral) sin SonarQube
        print(f"  Escaneando métodos con cognitive_complexity > {cc_threshold} ...")
        try:
            scan = ast.scan_project_complex_methods(project_path, threshold=cc_threshold)
        except ast.AnalyzerError as e:
            print(f"  ERROR: no se pudo escanear {project_key}: {e}")
            failed.append(project_key)
            continue
        final_df = scan.methods
        print(f"  {scan.files} ficheros analizados, {len(scan.errors)} con error")
        for error in scan.errors[:MAX_ERRORS_SHOWN]:
            print(f"    - {error['file']}: {error['message']}")
        if len(scan.errors) > MAX_ERRORS_SHOWN:
            print(f"    ... y {len(scan.errors) - MAX_ERRORS_SHOWN} más")
        scan_errors.extend({"project": project_key, **error} for error in scan.errors)

        if final_df.empty:
            print(f"  Sin métodos complejos para {project_key}. Saltando.")
            continue

        print(f"  Métodos complejos encontrados: {len(final_df)}")

        # Guardar CSV individual
        csv_name = f"final_methods_dataset_{project_key}.csv"
        csv_path = os.path.join(data_dir, csv_name)
        final_df.to_csv(csv_path, index=False)
        print(f"  Dataset guardado: {csv_path} ({len(final_df)} filas)")

    errors_path = os.path.join(data_dir, "scan_errors.csv")
    pd.DataFrame(scan_errors, columns=["project", "file", "message"]).to_csv(errors_path, index=False)
    if scan_errors:
        print(f"\n[AVISO] {len(scan_errors)} ficheros no se han podido analizar y sus métodos "
              f"faltan en el dataset: {errors_path}")
    if failed:
        sys.exit(f"ERROR: proyectos sin escanear: {', '.join(failed)}")
    print("\n--- Pipeline completado ---")


if __name__ == "__main__":
    main()