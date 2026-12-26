"""
Métricas AST de código Java con el analizador ast-analyzer.jar (JavaParser).

analyze_method y analyze_method_by_signature devuelven None si no hay resultado (y
avisan por stderr). El resto lanza AnalyzerError con el motivo.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from lib import config

JAVA_ANALYZER_JAR = str(config.JAR_PATH)
FILE_TIMEOUT = 120    # segundos para un fichero
SCAN_TIMEOUT = 3600   # segundos para un proyecto entero


class AnalyzerError(RuntimeError):
    """El analizador no ha podido dar un resultado; el mensaje dice por qué."""


def check_requirements() -> None:
    """Lanza AnalyzerError si falta java o el JAR del analizador."""
    if shutil.which("java") is None:
        raise AnalyzerError("no se encuentra 'java' en el PATH: instala un JDK 17 o posterior")
    if not Path(JAVA_ANALYZER_JAR).is_file():
        raise AnalyzerError(f"no existe {JAVA_ANALYZER_JAR}: compílalo como indica el README "
                            f"(sección «Compilación del analizador»)")


def _first_error_line(stderr: str, max_len: int = 400) -> str:
    """Extrae la primera línea significativa de error (Parse/Lexical error) del
    stderr de JavaParser para usarla como feedback conciso en los reintentos."""
    for line in stderr.splitlines():
        s = line.strip()
        if "Parse error" in s or "Lexical error" in s or s.startswith("Error al parsear"):
            return s[:max_len]
    return stderr.strip()[:max_len]


def _run_analyzer(args: list[str], timeout: int = FILE_TIMEOUT):
    """Ejecuta el JAR del analizador y devuelve el JSON que escribe."""
    try:
        result = subprocess.run(["java", "-jar", JAVA_ANALYZER_JAR, *args],
                                capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        check_requirements()
        raise AnalyzerError("no se pudo ejecutar java") from None
    except subprocess.TimeoutExpired:
        raise AnalyzerError(f"el analizador no ha terminado en {timeout} s") from None
    if result.returncode != 0:
        check_requirements()  # sin JAR, java solo dice «Unable to access jarfile»
        raise AnalyzerError(_first_error_line(result.stderr))
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise AnalyzerError(f"JSON inválido del analizador: {e}") from None


def _analyze_file(file_path: str, anchor: str) -> dict | list:
    if not os.path.isfile(file_path):
        raise AnalyzerError(f"no existe el fichero {file_path}")
    return _run_analyzer([file_path, anchor])


def _analyze_or_warn(file_path: str, anchor: str, context: str) -> dict | None:
    try:
        return _analyze_file(file_path, anchor)
    except AnalyzerError as e:
        print(f"  [WARN] Fallo al analizar {context}\n  {e}", file=sys.stderr)
        return None


def analyze_method(file_path: str, line: int) -> dict | None:
    """Analiza el método en `line` y devuelve sus métricas AST, o None si falla."""
    return _analyze_or_warn(file_path, str(line), f"{file_path}:{line}")


def analyze_method_by_signature(file_path: str, signature: str) -> dict | None:
    """Analiza el método por signatura (estable ante refactors, cuando las líneas cambian)."""
    return _analyze_or_warn(file_path, signature, f"{file_path} por signatura {signature}")


# Métodos de los últimos ficheros analizados, por contenido: los candidatos de un método
# comparten el mismo fichero de partida y no hace falta otra JVM para volver a medirlo.
_methods_by_content: "OrderedDict[bytes, list[dict]]" = OrderedDict()
_METHODS_CACHE_SIZE = 32


def analyze_all_methods(file_path: str) -> list[dict]:
    """Métricas de todos los métodos con cuerpo de un fichero (AnalyzerError si no parsea).

    No incluye los métodos de clases anónimas o locales: su complejidad ya cuenta en
    el método que los contiene.
    """
    path = Path(file_path)
    key = hashlib.sha256(path.read_bytes()).digest() if path.is_file() else None
    if key in _methods_by_content:
        _methods_by_content.move_to_end(key)
        return _methods_by_content[key]
    methods = _analyze_file(file_path, "--all")
    _methods_by_content[key] = methods
    while len(_methods_by_content) > _METHODS_CACHE_SIZE:
        _methods_by_content.popitem(last=False)
    return methods


@dataclass
class ScanResult:
    """Resultado de escanear un proyecto."""
    methods: pd.DataFrame                              # métodos con CC > umbral
    files: int                                         # ficheros .java leídos
    errors: list[dict] = field(default_factory=list)   # {file, message} de los no analizados


def scan_project_complex_methods(project_root: str, threshold: int = 15) -> ScanResult:
    """Detección local de métodos complejos (JavaParser, CC local, CC > umbral).

    Los métodos de los ficheros de `errors` no están en el resultado. Lanza AnalyzerError
    si no se puede escanear el proyecto.
    """
    data = _run_analyzer(["scan", project_root, str(threshold)], timeout=SCAN_TIMEOUT)
    if not isinstance(data, dict):
        raise AnalyzerError(f"{JAVA_ANALYZER_JAR} es de una versión anterior y no informa de "
                            f"los errores: vuelve a compilarlo")
    return ScanResult(pd.DataFrame(data["methods"]), data["files"], data["errors"])
