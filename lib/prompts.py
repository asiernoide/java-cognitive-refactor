"""
Prompts del bucle y mensajes que se envían al LLM.

Hay dos formatos de petición: individual (un método con una técnica) y lote (varios
métodos en un JSON, con todas sus técnicas). El baseline usa los mismos formatos, pero no
nombra ninguna técnica: pide alternativas y que el LLM diga después qué ha hecho.
"""

import json

from lib.techniques import is_alternative

TECHNIQUE_DESC = {
    "refactor_extract_method": (
        "Extract Method: extract cohesive blocks of the method body into new private "
        "method(s) and call them from the original method. Return the refactored original "
        "method and the new method(s)."
    ),
    "refactor_collapse_ifs_with_and": (
        "Collapse nested if statements into a single condition using && when it is "
        "semantically equivalent (the collapsed inner if must not have an else)."
    ),
    "refactor_lambda_map": (
        "Replace a foreach loop that transforms each element into a new collection with "
        "stream().map(...).collect(...)."
    ),
    "refactor_lambda_filter_map": (
        "Replace a foreach loop with a single if guard and a simple operation inside with "
        "stream().filter(...).map(...).collect(...)."
    ),
    "refactor_lambda_reduce": (
        "Replace a foreach loop that accumulates a single result (sum, count, "
        "concatenation, max/min) with stream().reduce(...) or stream().collect(...)."
    ),
}

SYSTEM_PROMPT = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. Respond ONLY with the refactored method's Java source code: no markdown "
    "fences, no explanations, no commentary. Preserve the exact method signature and the "
    "behavior of the original code. Return a single method declaration."
)

SYSTEM_PROMPT_JSON = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. Respond ONLY with a JSON object with exactly two fields: "
    "\"main_method\" (the refactored original method as a single Java method declaration, "
    "with the exact same signature) and \"new_methods\" (an array of new private Java "
    "method declarations). No other text, no markdown."
)

SYSTEM_PROMPT_BATCH = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. You receive a JSON object with an array of Java methods to refactor. "
    "Respond ONLY with a JSON object with a single field \"refactors\": an array of "
    "entries. For EVERY method id, provide ONE entry for EACH technique in its "
    "\"techniques\" array (e.g. if a method lists 2 techniques, output 2 entries for it). "
    "Each entry must be a JSON object with exactly: \"id\" (the input method id, an "
    "integer), \"technique\" (one of the allowed techniques for that method), "
    "\"main_method\" (the refactored original method as a single Java method declaration "
    "with the exact same signature as the input), and \"new_methods\" (an array of new "
    "private Java method declarations; an empty array when the technique is not Extract "
    "Method). Preserve the behavior of every method exactly. No text outside the JSON."
)

SYSTEM_PROMPT_BATCH_RETRY = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. You receive a JSON object with an array of Java methods that FAILED in "
    "a previous refactoring attempt. Each method includes an \"errors\" object that maps "
    "each technique to retry to the exact error (typically a Java parser/compile error) "
    "that the previous attempt with that technique produced. Respond ONLY with a JSON "
    "object with a single field \"refactors\": an array of entries. For EVERY method id, "
    "provide ONE entry for EACH technique in its \"techniques\" array. Each "
    "entry must be a JSON object with exactly: \"id\" (the input method id, an integer), "
    "\"technique\" (one of the allowed techniques for that method), \"main_method\" (the "
    "refactored original method as a single Java method declaration with the exact same "
    "signature as the input), and \"new_methods\" (an array of new private Java method "
    "declarations; an empty array when the technique is not Extract Method). FIX the "
    "errors shown in each method's \"errors\" field: the result MUST be syntactically "
    "valid Java that parses. Preserve behavior exactly. No text outside the JSON."
)


_BASELINE_TECHNIQUE = (
    "\"technique\" (a short English name of the refactoring technique or techniques you "
    "applied, separated by commas)"
)

SYSTEM_PROMPT_BASELINE = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. Respond ONLY with a JSON object with exactly three fields: "
    "\"main_method\" (the refactored original method as a single Java method declaration, "
    "with the exact same signature), \"new_methods\" (an array of new private Java "
    "method declarations; an empty array when there are none) and " + _BASELINE_TECHNIQUE +
    ". No other text, no markdown."
)

SYSTEM_PROMPT_BASELINE_BATCH = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. You receive a JSON object with an array of Java methods to refactor in "
    "whatever way you consider best. "
    "Respond ONLY with a JSON object with a single field \"refactors\": an array of "
    "entries. For EVERY method id, provide ONE entry for EACH name in its "
    "\"alternatives\" array: a different way of refactoring that method (e.g. if a method "
    "lists 2 alternatives, output 2 entries for it). "
    "Each entry must be a JSON object with exactly: \"id\" (the input method id, an "
    "integer), \"alternative\" (its name), " + _BASELINE_TECHNIQUE + ", "
    "\"main_method\" (the refactored original method as a single Java method declaration "
    "with the exact same signature as the input), and \"new_methods\" (an array of new "
    "private Java method declarations; an empty array when there are none). "
)

_BASELINE_BATCH_END = "Preserve the behavior of every method exactly. No text outside the JSON."
_BASELINE_BATCH_RETRY = (
    "These alternatives FAILED in a previous attempt: each method includes an \"errors\" "
    "object that maps each alternative to its exact error (typically a Java parser/compile "
    "error). FIX those errors: the result MUST be syntactically valid Java that parses. "
)


def single_messages(technique: str, signature: str, source: str,
                    error: str | None = None) -> list[dict]:
    """Petición de un método con una técnica. Con `error`, repite un intento rechazado.

    Extract Method responde con un JSON (main_method + new_methods); las demás técnicas,
    solo con el código del método. Una alternativa del baseline, con un JSON que además dice
    qué técnica ha usado.
    """
    if is_alternative(technique):
        return _baseline_messages(signature, source, error)
    extract = technique == "refactor_extract_method"
    user = (
        f"Refactor this method to reduce its cognitive complexity using the technique: "
        f"{TECHNIQUE_DESC[technique]}. Keep the exact signature `{signature}`"
        + (" for main_method. Do not change behavior." if extract
           else ". Do not change behavior. Return only the Java code.")
        + "\n\n```java\n" + source + "\n```"
    )
    if error:
        user += _previous_error("A previous attempt with this technique", error)
    return [{"role": "system", "content": SYSTEM_PROMPT_JSON if extract else SYSTEM_PROMPT},
            {"role": "user", "content": user}]


def _baseline_messages(signature: str, source: str, error: str | None) -> list[dict]:
    user = (f"Refactor this method to reduce its cognitive complexity. Keep the exact signature "
            f"`{signature}` for main_method. Do not change behavior.\n\n```java\n{source}\n```")
    if error:
        user += _previous_error("A previous attempt", error)
    return [{"role": "system", "content": SYSTEM_PROMPT_BASELINE}, {"role": "user", "content": user}]


def _previous_error(attempt: str, error: str) -> str:
    return (f"\n\n{attempt} was rejected with this error. Fix it: the result MUST be syntactically "
            f"valid Java that parses.\n{error}")


def batch_messages(methods: list[dict]) -> list[dict]:
    """Petición de un lote. `methods` lleva id, signature, techniques (alternatives en el
    baseline), source y, si es un reintento, `errors` ({técnica: error})."""
    retry = any("errors" in m for m in methods)
    if "alternatives" in methods[0]:
        system = SYSTEM_PROMPT_BASELINE_BATCH + _BASELINE_BATCH_RETRY * retry + _BASELINE_BATCH_END
    else:
        system = SYSTEM_PROMPT_BATCH_RETRY if retry else SYSTEM_PROMPT_BATCH
    return [{"role": "system", "content": system},
            {"role": "user", "content": json.dumps({"methods": methods}, ensure_ascii=False)}]
