"""Infraestructura común de la suite: rutas, requisitos, fallos conocidos,
analizador Java, git y un servidor LLM falso."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
JAR = ROOT / "ast-analyzer" / "ast-analyzer.jar"

HAVE_JAVA = shutil.which("java") is not None and JAR.is_file()
HAVE_GIT = shutil.which("git") is not None

# En CI (TFM_STRICT_TESTS=1) faltar java, el JAR o git es un error, no un motivo para omitir tests.
if os.getenv("TFM_STRICT_TESTS") == "1" and not (HAVE_JAVA and HAVE_GIT):
    raise RuntimeError(f"Modo estricto: faltan requisitos (java+JAR={HAVE_JAVA}, git={HAVE_GIT}). "
                       f"Compila el analizador: mvn -f ast-analyzer/pom.xml package")

requires_java = unittest.skipUnless(HAVE_JAVA, "requiere java y ast-analyzer/ast-analyzer.jar")
requires_git = unittest.skipUnless(HAVE_GIT, "requiere git")

ISSUES_URL = "https://github.com/asiernoide/java-cognitive-refactor/issues"


def known_bug(issue: int):
    """Marca un test del comportamiento ESPERADO que hoy falla por un fallo con issue abierta.

    El test describe lo que debe pasar, no lo que pasa ahora. Mientras el fallo exista,
    unittest lo cuenta como «expected failure» y la suite pasa. Cuando alguien lo arregle,
    pasará a «unexpected success» y la suite FALLARÁ: hay que quitar el decorador
    (y cerrar la issue) para que el test quede como protección permanente.
    """
    def decorate(test):
        test = unittest.expectedFailure(test)
        test.known_bug = f"{ISSUES_URL}/{issue}"
        return test
    return decorate


class TempDirTestCase(unittest.TestCase):
    """TestCase con un directorio temporal propio que se borra al terminar."""

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="tfm_test_"))
        self.addCleanup(rmtree, self.tmp)


def rmtree(path: Path) -> None:
    """Borra un árbol aunque contenga ficheros de solo lectura (objetos de git en Windows)."""
    def make_writable(func, p, _exc):
        os.chmod(p, 0o700)
        func(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=make_writable)
    else:
        shutil.rmtree(path, onerror=make_writable)


@contextlib.contextmanager
def captured_output():
    """Captura stdout/stderr de Python y de los subprocesos (git, java) en un StringIO.

    Redirige los descriptores 1 y 2 a un fichero temporal para que la salida de los
    procesos hijo no ensucie la del runner; al salir, la vuelca en el buffer devuelto.
    """
    buffer = io.StringIO()
    with tempfile.TemporaryFile(mode="w+b") as sink:
        sys.stdout.flush()
        sys.stderr.flush()
        saved = os.dup(1), os.dup(2)
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        try:
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                yield buffer
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])
            sink.seek(0)
            buffer.write(sink.read().decode("utf-8", errors="replace"))


def line_of(path: Path, needle: str) -> int:
    """Número de línea (1-based) de la primera línea que contiene `needle`."""
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if needle in line:
            return number
    raise AssertionError(f"no se encontró {needle!r} en {path}")


# ---------------------------------------------------------------------------
# Analizador Java
# ---------------------------------------------------------------------------

def run_jar(*args) -> subprocess.CompletedProcess:
    # La JVM escribe stderr con la codificación del sistema (cp1252 en Windows).
    return subprocess.run(["java", "-jar", str(JAR), *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def analyze(java_file: Path, anchor) -> dict:
    """Métricas de un método por línea o firma; falla el test si el analizador no responde."""
    result = run_jar(java_file, anchor)
    if result.returncode != 0:
        raise AssertionError(f"el analizador falló ({result.returncode}): {result.stderr}")
    return json.loads(result.stdout)


def scan(project: Path, threshold: int = -1) -> list[dict]:
    """Métodos de un proyecto con CC > umbral (umbral -1 = todos), en una sola JVM."""
    return scan_report(project, threshold)["methods"]


def scan_report(project: Path, threshold: int = -1) -> dict:
    """Salida completa del modo scan: methods, files y errors."""
    result = run_jar("scan", project, threshold)
    if result.returncode != 0:
        raise AssertionError(f"scan falló ({result.returncode}): {result.stderr}")
    return json.loads(result.stdout)


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def git(cwd: Path, *args) -> str:
    result = subprocess.run(["git", "-c", "user.name=tests", "-c", "user.email=tests@local",
                             *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return result.stdout


def init_repo(path: Path) -> None:
    git(path, "init", "-q")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "initial")


def commit_subjects(repo: Path) -> list[str]:
    return git(repo, "log", "--pretty=%s").splitlines()


def is_clean(repo: Path) -> bool:
    return git(repo, "status", "--porcelain").strip() == ""


# ---------------------------------------------------------------------------
# Servidor LLM falso (API compatible con OpenAI: POST {base}/chat/completions)
# ---------------------------------------------------------------------------

@dataclass
class Reply:
    """Respuesta del servidor falso a una petición."""
    content: str = ""
    status: int = 200
    raw_body: str | None = None          # cuerpo literal (errores HTTP o 200 que no es JSON)
    finish_reason: str = "stop"
    usage: dict = field(default_factory=lambda: {"prompt_tokens": 10, "completion_tokens": 5,
                                                 "total_tokens": 15})
    chunks: int = 1                      # en cuántos trozos SSE se envía el contenido
    chunk_delay: float = 0.0             # segundos entre trozos SSE
    sse: str | None = None               # cuerpo SSE literal (streams con errores o cortados)
    headers: dict = field(default_factory=dict)  # cabeceras añadidas o cambiadas


class FakeLLMServer:
    """Servidor HTTP local que imita el endpoint de chat de la API de OpenAI.

    `responder(request) -> Reply | str` decide cada respuesta a partir del JSON recibido.
    Todas las peticiones quedan en `self.requests` (path, cabeceras y cuerpo).
    Se usa como context manager o con start()/stop().
    """

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[dict] = []
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_class())
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    def _handler_class(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.requests.append({"path": self.path,
                                        "headers": {k.lower(): v for k, v in self.headers.items()},
                                        "json": body})
                reply = server.responder(body)
                if isinstance(reply, str):
                    reply = Reply(content=reply)
                if reply.status != 200 or reply.raw_body is not None:
                    self._send(reply.status, reply.raw_body or json.dumps(
                        {"error": {"message": f"HTTP {reply.status}"}}), headers=reply.headers)
                elif reply.sse is not None:
                    self._send(200, reply.sse, "text/event-stream", reply.headers)
                elif body.get("stream"):
                    self._stream(reply)
                else:
                    self._send(200, json.dumps({
                        "choices": [{"message": {"role": "assistant", "content": reply.content},
                                     "finish_reason": reply.finish_reason}],
                        "usage": reply.usage}))

            def _send(self, status, text, content_type="application/json", headers=()):
                data = text.encode("utf-8")
                self.send_response(status)
                for name, value in {"Content-Type": content_type,
                                    "Content-Length": str(len(data)), **dict(headers)}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, reply):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                size = max(1, -(-len(reply.content) // reply.chunks))
                parts = [reply.content[i:i + size] for i in range(0, len(reply.content), size)] or [""]
                pause = threading.Event()
                with contextlib.suppress(ConnectionError):  # el cliente puede cortar antes
                    for part in parts:
                        self._event({"choices": [{"delta": {"content": part},
                                                  "finish_reason": None}]})
                        pause.wait(reply.chunk_delay)
                    self._event({"choices": [{"delta": {}, "finish_reason": reply.finish_reason}],
                                 "usage": reply.usage})
                    self.wfile.write(b"data: [DONE]\n\n")

            def _event(self, payload):
                self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode("utf-8"))
                self.wfile.flush()

        return Handler
