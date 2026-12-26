"""Suite de tests de java-cognitive-refactor.

Ejecutar desde la raíz del repositorio:  python -m unittest discover -s tests -v

Este módulo se importa antes que cualquier test y aísla la suite del entorno de la
máquina: fija una configuración conocida (load_dotenv() no sobrescribe variables ya
definidas, así que el .env real no se usa) y apunta el LLM a un puerto cerrado para
que ningún test pueda hacer llamadas reales ni gastar tokens.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_SANDBOX = Path(tempfile.mkdtemp(prefix="tfm_tests_"))
atexit.register(shutil.rmtree, _SANDBOX, ignore_errors=True)

os.environ.update({
    # Rutas: nada se escribe en data/, projects/ ni out/ del repositorio.
    "DATA_DIR": str(_SANDBOX / "data"),
    "PROJECTS_DIR": str(_SANDBOX / "projects"),
    "WORK_DIR": str(_SANDBOX / "out"),
    "CLASSIFIED_DATASET": str(_SANDBOX / "classified.csv"),
    # LLM: puerto 9 (discard) en local; los tests que lo necesitan levantan su propio servidor.
    "LLM_BASE_URL": "http://127.0.0.1:9/v1",
    "LLM_API_KEY": "test-key",
    "LLM_MODEL": "fake-model",
    "LLM_REASONING_EFFORT": "",
    "LLM_STALL_TIMEOUT": "10",
    "OPENCODE_SESSION_ID": "tests",
    # Bucle: valores por defecto conocidos (cada test fija explícitamente lo que comprueba).
    "REFACTOR_MODE": "stream",
    "REFACTOR_RUN_TESTS": "never",
    "REFACTOR_CYCLO_PENALTY": "1",
    "REFACTOR_MAX_CYCLO_DELTA_PCT": "0",
    "REFACTOR_SEED": "42",
    "SHOW_TERMINAL": "0",
    "CC_THRESHOLD": "15",
})
