"""
Cliente OpenAI-compatible para el LLM (contrato único: POST {base}/chat/completions,
vale para OpenAI, OpenRouter, Ollama, etc.). Config vía variables de entorno LLM_*
(LLM_BASE_URL, LLM_API_KEY, LLM_MODEL, LLM_TEMPERATURE, LLM_MAX_TOKENS,
LLM_TIMEOUT, LLM_STALL_TIMEOUT, LLM_REASONING_EFFORT). Probe: python lib/llm_client.py
"""

import json
import os
import time
import uuid
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv

load_dotenv()

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TEMPERATURE = 0.2
DEFAULT_MAX_TOKENS = 2048
DEFAULT_TIMEOUT = 120
MAX_RETRIES = 2


def _load_session_id() -> str:
    """ID de sesión estable (header x-opencode-session); OPENCODE_SESSION_ID o UUID persistente."""
    env = os.getenv("OPENCODE_SESSION_ID")
    if env:
        return env
    f = Path(os.getenv("DATA_DIR", "data")) / "opencode_session.id"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists():
            sid = f.read_text(encoding="utf-8").strip()
            if sid:
                return sid
        sid = str(uuid.uuid4())
        f.write_text(sid, encoding="utf-8")
        return sid
    except OSError:
        return str(uuid.uuid4())


SESSION_ID = _load_session_id()

_RETRY_STATUS = {429, 500, 502, 503, 504}

# Espera máxima que se acepta en un Retry-After (segundos). Si el proveedor pide más
# (p. ej. cuota agotada), se da el error en vez de dejar el bucle parado.
MAX_RETRY_AFTER = 300

# Proveedores que siempre exigen clave: sin ella no merece la pena empezar.
_KEY_REQUIRED_HOSTS = {"api.openai.com", "openrouter.ai", "opencode.ai"}


class LLMError(RuntimeError):
    """Error de la llamada al LLM (HTTP, conexión o formato).

    `usage` son los tokens consumidos si el proveedor llegó a responder. `retryable` indica
    si repetir la misma petición puede funcionar: no con una petición rechazada, una
    respuesta que no cabe en max_tokens o una generación que agota su tiempo.
    """

    def __init__(self, message, usage=None, retryable=True):
        super().__init__(message)
        self.usage = usage
        self.retryable = retryable


class LLMClient:
    def __init__(self, base_url=None, api_key=None, model=None, temperature=None,
                 max_tokens=None, timeout=None, reasoning_effort=None):
        self.base_url = (base_url or os.getenv("LLM_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else os.getenv("LLM_API_KEY", "")
        self.model = model or os.getenv("LLM_MODEL") or DEFAULT_MODEL
        self.temperature = float(
            temperature if temperature is not None
            else os.getenv("LLM_TEMPERATURE", DEFAULT_TEMPERATURE)
        )
        self.max_tokens = int(
            max_tokens if max_tokens is not None
            else os.getenv("LLM_MAX_TOKENS", DEFAULT_MAX_TOKENS)
        )
        self.timeout = int(
            timeout if timeout is not None
            else os.getenv("LLM_TIMEOUT", DEFAULT_TIMEOUT)
        )
        # Si se pide el uso de tokens en las respuestas en streaming; se desactiva con
        # los proveedores que no aceptan stream_options.
        self.stream_usage = True
        self.reasoning_effort = (
            reasoning_effort if reasoning_effort is not None
            else os.getenv("LLM_REASONING_EFFORT") or None
        )

    @property
    def missing_required_key(self) -> bool:
        """No hay clave y el proveedor configurado la exige (un servidor local, no)."""
        return not self.api_key and urlsplit(self.base_url).hostname in _KEY_REQUIRED_HOSTS

    def chat(self, messages, json_mode=False, temperature=None, max_tokens=None,
             reasoning_effort=None, timeout=None, stream=False):
        """Envía un chat y devuelve (contenido, usage). stream=True lee SSE (necesario
        para generaciones largas: el gateway corta las no-streaming)."""
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature if temperature is None else temperature,
            "max_tokens": self.max_tokens if max_tokens is None else max_tokens,
        }
        effort = reasoning_effort if reasoning_effort is not None else self.reasoning_effort
        if effort:
            payload["reasoning_effort"] = effort
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if stream:
            payload["stream"] = True
            if self.stream_usage:
                payload["stream_options"] = {"include_usage": True}

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "opencode-tfm-refactor/0.1",
            "x-opencode-session": SESSION_ID,  # requerido por OpenCode Go (estable)
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        timeout = timeout or self.timeout
        try:
            return self._post(url, headers, payload, timeout=timeout, stream=stream)
        except LLMError as e:
            # Hay proveedores que rechazan stream_options: se repite sin él
            if "stream_options" not in payload or not str(e).startswith(("HTTP 400", "HTTP 422")):
                raise
        del payload["stream_options"]
        result = self._post(url, headers, payload, timeout=timeout, stream=stream)
        self.stream_usage = False
        return result

    def chat_json(self, messages, temperature=None, max_tokens=None, timeout=None,
                  stream=False):
        """Devuelve (dict_parseado, usage). Pide JSON; si el proveedor no
        soporta response_format, reintenta sin él y extrae el primer objeto JSON."""
        try:
            content, usage = self.chat(messages, json_mode=True,
                                       temperature=temperature, max_tokens=max_tokens,
                                       timeout=timeout, stream=stream)
        except LLMError as e:
            if "response_format" not in str(e):
                raise
            content, usage = self.chat(messages, json_mode=False,
                                       temperature=temperature, max_tokens=max_tokens,
                                       timeout=timeout, stream=stream)
        try:
            return extract_json_object(content), usage
        except LLMError as e:
            e.usage = usage  # la respuesta no sirve, pero sus tokens se han gastado
            raise

    def _post(self, url, headers, payload, timeout=None, stream=False):
        total_timeout = timeout or self.timeout
        # En streaming, el timeout del socket es (conexión, espera entre datos):
        # un stream que deja de enviar datos falla rápido, mientras que el deadline
        # TOTAL (que sí permite generaciones muy largas) lo vigila _consume_sse.
        stall_timeout = int(os.getenv("LLM_STALL_TIMEOUT", "120"))
        req_timeout = (15, stall_timeout) if stream else total_timeout
        for attempt in range(MAX_RETRIES + 1):
            delay = 2 ** attempt
            try:
                with requests.post(url, headers=headers, json=payload,
                                   timeout=req_timeout, stream=stream) as resp:
                    if resp.status_code == 200:
                        if stream:
                            return self._consume_sse(resp, total_timeout)
                        return self._parse_response(resp)
                    error = LLMError(f"HTTP {resp.status_code}: {resp.text[:400]}",
                                     retryable=resp.status_code in _RETRY_STATUS)
                    wait = _retry_after(resp)
                    if wait is not None:
                        delay = wait
            except requests.RequestException as e:  # también si se corta a mitad del stream
                error = LLMError(f"Error de conexión: {e}")
            except LLMError as e:
                error = e

            if not error.retryable or attempt == MAX_RETRIES or delay > MAX_RETRY_AFTER:
                raise error
            time.sleep(delay)

    @staticmethod
    def _parse_response(resp):
        """Extrae (contenido, usage) de una respuesta 200 no-streaming.

        Un 200 con cuerpo no-JSON o sin choices (p. ej. una página de error del
        gateway) se convierte en LLMError para que los reintentos del llamador
        lo traten como un fallo del LLM y no como un crash.
        """
        try:
            data = resp.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise LLMError(f"HTTP 200 con formato inesperado: {resp.text[:400]!r}") from None
        _check_finish_reason(choice.get("finish_reason"), data.get("usage"))
        return content, data.get("usage")

    @staticmethod
    def _consume_sse(resp, timeout):
        """Lee SSE según llega acumulando content + usage. Corta al pasar `timeout` segundos
        en total; los silencios los corta el timeout de lectura del socket."""
        content = []
        usage = None
        finish_reason = None
        done = False
        deadline = time.monotonic() + timeout
        # En bytes: SSE es siempre UTF-8, aunque la cabecera no lo diga
        for raw in resp.iter_lines():
            if time.monotonic() > deadline:
                raise LLMError(f"la generación agotó el tiempo de espera (>{timeout}s)",
                               usage, retryable=False)
            if not raw.startswith(b"data:"):
                continue
            data = raw[5:].strip()
            if data == b"[DONE]":
                done = True
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if chunk.get("error"):
                raise LLMError(f"error del proveedor durante la generación: "
                               f"{json.dumps(chunk['error'], ensure_ascii=False)[:400]}", usage)
            usage = chunk.get("usage") or usage
            for choice in (chunk.get("choices") or [])[:1]:
                content.append((choice.get("delta") or {}).get("content") or "")
                finish_reason = choice.get("finish_reason") or finish_reason
        if not done and not finish_reason:
            raise LLMError("el stream se cortó antes de terminar la respuesta", usage)
        _check_finish_reason(finish_reason, usage)
        return "".join(content), usage


def _check_finish_reason(reason, usage):
    """Una respuesta incompleta es un error, no una respuesta."""
    if reason == "length":
        raise LLMError("respuesta truncada por el límite de tokens (finish_reason=length)",
                       usage, retryable=False)
    if reason == "content_filter":
        raise LLMError("respuesta cortada por el filtro de contenido del proveedor "
                       "(finish_reason=content_filter)", usage, retryable=False)


def _retry_after(resp) -> float | None:
    """Segundos de espera que pide el proveedor (Retry-After: segundos o fecha HTTP)."""
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def extract_json_object(text):
    """Extrae y parsea el primer objeto JSON {...} del texto (fallback robusto
    cuando el proveedor no soporta response_format y añade texto extra)."""
    start = text.find("{")
    if start == -1:
        raise LLMError("No se encontró un objeto JSON en la respuesta: " + text[:200])
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError as e:
                    raise LLMError(f"JSON inválido en la respuesta: {e}") from e
    raise LLMError("JSON sin cerrar en la respuesta del LLM")


if __name__ == "__main__":
    print("Probando el cliente LLM (OpenAI-compatible)...")
    client = LLMClient()
    if not client.api_key:
        print("AVISO: LLM_API_KEY no está definida en .env")
    print(f"  base_url : {client.base_url}")
    print(f"  model    : {client.model}")
    text, usage = client.chat([{"role": "user", "content": "Responde solo con: OK"}])
    print("Respuesta:", text.strip())
    print("Usage:", usage)