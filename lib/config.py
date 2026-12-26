"""
Configuración del proyecto: única definición de cada variable de entorno, con su valor por
defecto y su descripción.

Los valores por defecto son los de los experimentos (los mismos que `.env.example`). Las
rutas relativas parten de la raíz del repositorio, se lance el script desde donde se lance.

    from lib import config
    cfg = config.load()            # lee el .env y el entorno; importar este módulo no lee nada
    cfg.data_dir, cfg.cyclo_penalty

`python -m lib.config` imprime la tabla de variables del README; la suite comprueba que el
README y `.env.example` coinciden con este módulo.
"""

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
JAR_PATH = ROOT / "ast-analyzer" / "ast-analyzer.jar"


class ConfigError(ValueError):
    """Una variable de entorno tiene un valor que no se entiende."""


def _path(value: str) -> Path:
    return ROOT / Path(value).expanduser()  # si es absoluta, se queda como está


def _flag(value: str) -> bool:
    value = value.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ValueError("se espera 1 o 0")


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise ValueError("se espera un número mayor que 0")
    return number


def _one_of(*options: str):
    def convert(value: str) -> str:
        if value not in options:
            raise ValueError(f"se espera {' o '.join(options)}")
        return value
    return convert


def _setting(env: str, default: str, help: str, convert=str, allow_empty: bool = False):
    """Campo de Config que se lee de la variable `env`. Una variable vacía vale lo mismo que
    una sin definir, salvo con `allow_empty`."""
    return field(metadata={"env": env, "default": default, "help": help, "convert": convert,
                           "allow_empty": allow_empty})


@dataclass(frozen=True)
class Config:
    # --- Rutas y umbral ------------------------------------------------------
    projects_dir: Path = _setting(
        "PROJECTS_DIR", "projects", "Proyectos a analizar (una carpeta por proyecto)", _path)
    data_dir: Path = _setting("DATA_DIR", "data", "Datasets y logs", _path)
    work_dir: Path = _setting("WORK_DIR", "out", "Copias de trabajo del refactor", _path)
    classified_dataset: Path = _setting(
        "CLASSIFIED_DATASET", "analysis/output/aggregated_method_data_metrics_labels.csv",
        "Dataset con las técnicas recomendadas: lo escribe `metrics_classifier.py` y lo lee el "
        "bucle", _path)
    cc_threshold: int = _setting(
        "CC_THRESHOLD", "15", "Complejidad cognitiva a partir de la cual un método entra en el "
        "dataset", int)

    # --- Refactorización -----------------------------------------------------
    cyclo_penalty: float = _setting(
        "REFACTOR_CYCLO_PENALTY", "1", "λ: penalización por cada punto de ciclomática añadido", float)
    max_cyclo_delta_pct: float = _setting(
        "REFACTOR_MAX_CYCLO_DELTA_PCT", "0", "Aumento máximo de ciclomática de un candidato, en % "
        "(0 = sin límite)", float)
    seed: int = _setting("REFACTOR_SEED", "42", "Semilla de los desempates", int)
    mode: str = _setting(
        "REFACTOR_MODE", "batch", "`batch` (varios métodos por petición) o `stream` (una petición "
        "por método y técnica)", _one_of("batch", "stream"))
    strategy: str = _setting(
        "REFACTOR_STRATEGY", "recommended", "`recommended` (el LLM aplica las técnicas recomendadas) o "
        "`baseline` (elige él cómo refactorizar, con el mismo número de candidatos) o `combined` "
        "(un candidato con varias técnicas)", _one_of("recommended", "baseline", "combined"))
    max_steps: int = _setting(
        "REFACTOR_MAX_STEPS", "1", "Refactors encadenados por método: con más de 1, sigue mientras quede "
        "código con CC > `CC_THRESHOLD` y mejore. Con `combined`, transformaciones de su única petición",
        _positive)
    llm_concurrency: int = _setting(
        "REFACTOR_LLM_CONCURRENCY", "1", "Peticiones simultáneas al LLM dentro de un proyecto (con "
        "`run_parallel.py`, por worker)", _positive)
    max_tokens: int = _setting(
        "REFACTOR_MAX_TOKENS", "300000", "Límite de tokens de salida de una petición individual", int)
    stream_timeout: int = _setting(
        "REFACTOR_STREAM_TIMEOUT", "1800", "Segundos máximos de una petición individual", int)
    batch_max_tokens: int = _setting(
        "REFACTOR_BATCH_MAX_TOKENS", "300000", "Límite de tokens de salida de un lote", int)
    batch_timeout: int = _setting(
        "REFACTOR_BATCH_TIMEOUT", "600", "Segundos mínimos que se conceden a un lote (crece con su "
        "tamaño)", int)
    retries: int = _setting(
        "REFACTOR_BATCH_RETRIES", "2", "Reintentos de cada técnica rechazada, con el error exacto "
        "(en los dos modos)", int)
    stream_fallback: bool = _setting(
        "REFACTOR_STREAM_FALLBACK", "1", "Último intento individual de lo que sigue fallando tras "
        "los reintentos del lote", _flag)
    batch_max_methods: int = _setting(
        "REFACTOR_BATCH_MAX_METHODS", "3", "Métodos por lote", int)
    batch_output_budget: int = _setting(
        "REFACTOR_BATCH_OUTPUT_BUDGET", "6000", "Tokens de salida estimados por lote: si se "
        "superan, el lote se divide", int)
    run_tests: str = _setting(
        "REFACTOR_RUN_TESTS", "never", "Experimental: ejecuta la suite del proyecto antes y "
        "después. `never`, `auto` (si tiene tests) o `always`", _one_of("never", "auto", "always"))

    # --- Interfaz ------------------------------------------------------------
    show_terminal: bool = _setting(
        "SHOW_TERMINAL", "0", "Con `1`, abre una consola aparte con el progreso del bucle", _flag)

    # --- LLM (API compatible con OpenAI) -------------------------------------
    llm_base_url: str = _setting(
        "LLM_BASE_URL", "https://opencode.ai/zen/go/v1", "URL base de la API")
    llm_api_key: str = _setting(
        "LLM_API_KEY", "", "Clave de la API (no hace falta con un servidor local como Ollama)")
    llm_model: str = _setting("LLM_MODEL", "deepseek-v4.1-flash", "Modelo")
    llm_temperature: float = _setting("LLM_TEMPERATURE", "0.2", "Temperatura", float)
    llm_max_tokens: int = _setting(
        "LLM_MAX_TOKENS", "300000", "Límite de tokens de salida cuando la petición no fija otro", int)
    llm_timeout: int = _setting(
        "LLM_TIMEOUT", "120", "Segundos máximos de una petición sin streaming", int)
    llm_stall_timeout: int = _setting(
        "LLM_STALL_TIMEOUT", "120", "Segundos sin recibir datos tras los que se corta una "
        "respuesta en streaming", int)
    llm_reasoning_effort: str = _setting(
        "LLM_REASONING_EFFORT", "low", "Esfuerzo de razonamiento (vacío = no se envía; hay modelos "
        "que no lo admiten)", allow_empty=True)
    opencode_session_id: str = _setting(
        "OPENCODE_SESSION_ID", "", "Identificador de sesión de OpenCode (vacío = se genera y se "
        "guarda en `DATA_DIR`)")


def load(env: dict | None = None) -> Config:
    """Configuración actual: variables de entorno y, si no están definidas, el `.env`.

    Con `env` se usa ese diccionario y no se lee nada más.
    """
    if env is None:
        load_dotenv(ROOT / ".env")
        env = os.environ
    values = {}
    for f in fields(Config):
        setting = f.metadata
        raw = env.get(setting["env"])
        if raw is None or (not raw.strip() and not setting["allow_empty"]):
            raw = setting["default"]
        try:
            values[f.name] = setting["convert"](raw)
        except ValueError as e:
            detail = "se espera un número" if str(e).startswith(("invalid literal", "could not convert")) else e
            raise ConfigError(f"{setting['env']}={raw!r} no es válido: {detail}") from None
    return Config(**values)


def markdown_table() -> str:
    """Tabla de variables para el README."""
    rows = ["| Variable | Por defecto | Qué controla |", "|---|---|---|"]
    for f in fields(Config):
        default = f"`{f.metadata['default']}`" if f.metadata["default"] else "(vacío)"
        rows.append(f"| `{f.metadata['env']}` | {default} | {f.metadata['help']} |")
    return "\n".join(rows)


if __name__ == "__main__":
    print(markdown_table())
