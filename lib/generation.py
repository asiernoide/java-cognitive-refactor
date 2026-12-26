"""
Generación de refactors con el LLM: un método con una técnica por petición (`SingleCalls`)
o varios métodos con todas sus técnicas (`BatchCalls`).

Las dos estrategias reciben lo mismo (métodos y técnicas que faltan, con el error del
intento anterior si es un reintento) y devuelven lo mismo (`Answers`), así que el bucle no
distingue entre ellas.
"""

import time
from dataclasses import dataclass, field
from pathlib import Path

from lib import prompts
from lib.config import Config
from lib.java_source import JavaFile, clean_code
from lib.llm_client import LLMError
from lib.refactor_log import LLM_CALL
from lib.run_log import RunLog
from lib.techniques import is_free

# Veces que se hace una petición si el fallo es pasajero (el cliente ya reintenta por su
# cuenta los errores HTTP; esto cubre además las respuestas que no traen el JSON pedido).
ATTEMPTS = 3


@dataclass(frozen=True)
class Method:
    """Método localizado en la copia de trabajo, con sus métricas de partida."""
    project: str
    work_path: Path
    file: str
    start_line: int        # en el proyecto original: identifica el método en el log
    techniques: tuple[str, ...]   # candidatos que se piden al LLM: técnicas, salvo en otras estrategias
    recommended: tuple[str, ...]  # técnicas recomendadas
    base: dict             # métricas y firma en la copia
    original: JavaFile     # el fichero antes de refactorizarlo
    step: int = 1          # paso, si se encadenan refactors (REFACTOR_MAX_STEPS)
    dataset_signature: str | None = None  # firma del método del dataset, si en este paso es otro

    @property
    def source(self) -> str:
        return self.original.source_of(self.base)

    @property
    def cc(self) -> int:
        return int(self.base["cognitive_complexity"])

    @property
    def cyclo(self) -> int:
        return int(self.base["cyclomatic_complexity"])

    @property
    def where(self) -> dict:
        """Campos que identifican el método en el log."""
        signature = self.base["method_signature"]
        return {"project": self.project, "file": self.file, "start_line": self.start_line,
                "signature": self.dataset_signature or signature,
                **({"step": self.step, "target": signature} if self.step > 1 else {})}


@dataclass(frozen=True)
class Request:
    """Lo que se pide de un método en una vuelta: sus técnicas pendientes y, en un
    reintento, el error del intento anterior de cada una."""
    method: Method
    techniques: tuple[str, ...]
    errors: dict[str, str] | None = None


@dataclass(frozen=True)
class Proposal:
    """Refactor que devuelve el LLM, sin comprobar."""
    technique: str
    main_method: str
    new_methods: list[str]
    origin: str                 # petición que lo generó (ver docs/log-schema.md)
    tokens: int | None = None   # solo si la petición generó este refactor y nada más
    declared: str | None = None  # qué dice haber usado el LLM, si no se le indica la técnica


@dataclass
class Answers:
    """Respuestas a una lista de peticiones, por su posición en la lista."""
    proposals: dict[int, list[Proposal]] = field(default_factory=dict)
    # Peticiones que se han quedado sin respuesta utilizable: motivo de cada técnica
    unanswered: dict[int, dict[str, str]] = field(default_factory=dict)


def _token_usage(usage: dict | None) -> dict:
    """Tokens de una llamada tal como los informa el proveedor (None = no los informa)."""
    usage = usage or {}
    return {"prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "tokens": usage.get("total_tokens")}


def _ask(log: RunLog, where: dict, call):
    """Hace una petición, la repite si el fallo es pasajero y registra cada intento.

    `call()` devuelve (respuesta, usage). Devuelve (respuesta, tokens); lanza el último
    LLMError si no hay respuesta utilizable.
    """
    for attempt in range(ATTEMPTS):
        try:
            answer, usage = call()
        except LLMError as e:
            log.write(LLM_CALL, **where, ok=False, reason=f"LLM error: {e}", **_token_usage(e.usage))
            # una respuesta truncada, por ejemplo, volvería a truncarse
            if not e.retryable or attempt == ATTEMPTS - 1:
                raise
            time.sleep(3 ** attempt)
        else:
            tokens = _token_usage(usage)
            log.write(LLM_CALL, **where, ok=True, **tokens)
            return answer, tokens["tokens"]


def _declared(answer: dict, technique: str) -> str | None:
    """Lo que el LLM dice haber hecho, si no se le ha indicado la técnica."""
    return str(answer.get("technique") or "") if is_free(technique) else None


class SingleCalls:
    """Una petición por método y técnica (REFACTOR_MODE=stream)."""

    def __init__(self, client, cfg: Config, log: RunLog, origin: str = "stream"):
        self.client, self.cfg, self.log, self.origin = client, cfg, log, origin

    def fits(self, methods: list[Method]) -> bool:
        """Si los métodos caben en un mismo grupo."""
        return len(methods) == 1

    def generate(self, requests: list[Request]) -> Answers:
        answers = Answers()
        for i, request in enumerate(requests):
            for technique in request.techniques:
                try:
                    answers.proposals.setdefault(i, []).append(self._one(request, technique))
                except LLMError as e:
                    answers.unanswered.setdefault(i, {})[technique] = f"LLM error: {e}"
        return answers

    def _one(self, request: Request, technique: str) -> Proposal:
        method, retry = request.method, request.errors is not None
        messages = prompts.single_messages(technique, method.base["method_signature"], method.source,
                                           (request.errors or {}).get(technique),
                                           method.recommended, self.cfg.max_steps)
        as_json = technique == "refactor_extract_method" or is_free(technique)
        chat = self.client.chat_json if as_json else self.client.chat
        answer, tokens = _ask(
            self.log, {**method.where, "technique": technique, "mode": "stream", "retry": retry},
            lambda: chat(messages, max_tokens=self.cfg.max_tokens, timeout=self.cfg.stream_timeout,
                         stream=True))
        origin = "stream_retry" if retry else self.origin
        if isinstance(answer, dict):
            return Proposal(technique, answer.get("main_method") or "", answer.get("new_methods") or [],
                            origin, tokens, _declared(answer, technique))
        return Proposal(technique, clean_code(answer), [], origin, tokens)


class BatchCalls:
    """Varios métodos por petición, con respuesta en JSON (REFACTOR_MODE=batch)."""

    def __init__(self, client, cfg: Config, log: RunLog):
        self.client, self.cfg, self.log = client, cfg, log

    def fits(self, methods: list[Method]) -> bool:
        """Si los métodos caben en un lote, por número y por tamaño de la respuesta."""
        return len(methods) <= max(1, self.cfg.batch_max_methods) and (
            len(methods) == 1 or self._output_tokens([Request(m, m.techniques) for m in methods])
            <= self.cfg.batch_output_budget)

    def generate(self, requests: list[Request]) -> Answers:
        retry = requests[0].errors is not None
        # Tiempo total según el tamaño de la salida: un Extract Method grande puede pasar de
        # 90.000 tokens. Un stream parado lo corta antes LLM_STALL_TIMEOUT.
        timeout = max(self.cfg.batch_timeout,
                      min(2400, int(self._output_tokens(requests) / 30) * 3 + 300))
        where = {"project": requests[0].method.project, "mode": "batch", "retry": retry,
                 "methods": len(requests), "start_lines": [r.method.start_line for r in requests]}
        if requests[0].method.step > 1:
            where["step"] = requests[0].method.step
        try:
            data, _tokens = _ask(self.log, where, lambda: self.client.chat_json(
                prompts.batch_messages(requests, self.cfg.max_steps), max_tokens=self.cfg.batch_max_tokens,
                timeout=timeout, stream=True))
        except LLMError as e:
            if len(requests) == 1:
                return Answers(unanswered={0: dict.fromkeys(requests[0].techniques, f"LLM error: {e}")})
            return self._split(requests)

        answers = Answers()
        origin = "batch_retry" if retry else "batch"
        for r in data.get("refactors") or []:
            if isinstance(r, dict) and r.get("id") in range(len(requests)):
                technique = prompts.candidate_name(r, requests[0].techniques[0])
                answers.proposals.setdefault(r["id"], []).append(
                    Proposal(technique, r.get("main_method") or "", r.get("new_methods") or [],
                             origin, declared=_declared(r, technique)))
        return answers

    def _split(self, requests: list[Request]) -> Answers:
        """Sin respuesta para el lote entero: se repite por mitades."""
        middle = len(requests) // 2
        answers = self.generate(requests[:middle])
        second = self.generate(requests[middle:])
        answers.proposals.update({i + middle: p for i, p in second.proposals.items()})
        answers.unanswered.update({i + middle: e for i, e in second.unanswered.items()})
        return answers

    @staticmethod
    def _output_tokens(requests: list[Request]) -> int:
        """Estimación de los tokens de salida: el código de cada método, una vez por técnica."""
        return sum(len(r.method.source) // 3 * len(r.techniques) + 200 for r in requests)
