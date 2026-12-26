"""
Métricas AST de código Java con el analizador ast-analyzer.jar (JavaParser).

analyze_method y analyze_method_by_signature devuelven None si no hay resultado (y
avisan por stderr). El resto lanza AnalyzerError con el motivo.
"""

import atexit
import contextlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
from collections import deque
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


def _run_analyzer(args: list[str], timeout: int):
    """Ejecuta el JAR del analizador una vez y devuelve el JSON que escribe."""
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


class _Server:
    """Proceso del analizador en modo `serve`, que atiende todas las mediciones.

    Arrancar una JVM cuesta mucho más que medir un fichero. Se inicia con la primera
    petición y, si se cierra o se queda colgado, se arranca otro. Se puede usar desde
    varios hilos: atiende las peticiones de una en una.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self._jar = None
        self._answers = None
        self._stderr = None

    def ask(self, request: dict, timeout: int = FILE_TIMEOUT):
        """Resultado de una petición; lanza AnalyzerError si el analizador da un error."""
        line = json.dumps(request)
        with self._lock:
            answer = self._send(line, timeout) or self._send(line, timeout)  # por si se había cerrado
            if answer is None:
                detail = " ".join(self._stderr).strip()[:400]
                raise AnalyzerError(f"el analizador se cierra sin responder{': ' + detail if detail else ''}. "
                                    f"Si {JAVA_ANALYZER_JAR} es de una versión anterior, vuelve a compilarlo")
        if "error" in answer:
            raise AnalyzerError(_first_error_line(answer["error"]))
        return answer["result"]

    def _send(self, line: str, timeout: int) -> dict | None:
        """Respuesta del proceso, o None si se ha cerrado."""
        if self._process is None or self._process.poll() is not None or self._jar != JAVA_ANALYZER_JAR:
            self._start()
        try:
            self._process.stdin.write(line + "\n")
            self._process.stdin.flush()
            answer = self._answers.get(timeout=timeout)
        except OSError:
            answer = None
        except queue.Empty:
            self.stop()
            raise AnalyzerError(f"el analizador no ha terminado en {timeout} s") from None
        if answer is None:
            self.stop()
            return None
        return json.loads(answer)

    def _start(self) -> None:
        self.stop()
        check_requirements()
        self._jar = JAVA_ANALYZER_JAR
        self._process = subprocess.Popen(
            ["java", "-jar", self._jar, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        self._answers = queue.Queue()
        self._stderr = deque(maxlen=20)
        # Un hilo por salida: así hay tiempo máximo de espera también en Windows
        threading.Thread(target=_read_answers, args=(self._process.stdout, self._answers), daemon=True).start()
        threading.Thread(target=_keep_stderr, args=(self._process.stderr, self._stderr), daemon=True).start()

    def stop(self) -> None:
        """Cierra el proceso, si está en marcha."""
        process, self._process = self._process, None
        if process is None:
            return
        with contextlib.suppress(OSError):
            process.stdin.close()  # sin entrada, el servidor termina
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _read_answers(stream, answers: queue.Queue) -> None:
    with stream:
        for line in stream:
            answers.put(line)
    answers.put(None)


def _keep_stderr(stream, lines: deque) -> None:
    with stream:
        lines.extend(stream)


_server = _Server()
atexit.register(_server.stop)


def _analyze_file(file_path: str, anchor: str) -> dict | list:
    if not os.path.isfile(file_path):
        raise AnalyzerError(f"no existe el fichero {file_path}")
    return _server.ask({"file": os.path.abspath(file_path), "anchor": anchor})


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


def analyze_all_methods(file_path: str) -> list[dict]:
    """Métricas de todos los métodos con cuerpo de un fichero (AnalyzerError si no parsea).

    No incluye los métodos de clases anónimas o locales: su complejidad ya cuenta en
    el método que los contiene.
    """
    return _analyze_file(file_path, "--all")


def analyze_source(source: str) -> list[dict]:
    """Como `analyze_all_methods`, con el código en memoria."""
    return _server.ask({"source": source, "anchor": "--all"})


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
