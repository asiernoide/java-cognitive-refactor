"""
Prompts del bucle y mensajes que se envían al LLM.

Hay dos formatos de petición: individual (un método con una técnica) y lote (varios
métodos en un JSON, con todas sus técnicas). Las estrategias `baseline` (sin nombrar ninguna
técnica) y `combined` (varias técnicas en un candidato) usan los mismos formatos y piden además
que el LLM diga qué ha hecho.
"""

import json

from lib.techniques import COMBINED, is_alternative, is_free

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


_WHAT_WAS_USED = (
    "\"technique\" (a short English name of the refactoring technique or techniques you "
    "applied, separated by commas)"
)

SYSTEM_PROMPT_FREE = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. Respond ONLY with a JSON object with exactly three fields: "
    "\"main_method\" (the refactored original method as a single Java method declaration, "
    "with the exact same signature), \"new_methods\" (an array of new private Java "
    "method declarations; an empty array when there are none) and " + _WHAT_WAS_USED +
    ". No other text, no markdown."
)

_BATCH_BASELINE = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. You receive a JSON object with an array of Java methods to refactor in "
    "whatever way you consider best. "
    "Respond ONLY with a JSON object with a single field \"refactors\": an array of "
    "entries. For EVERY method id, provide ONE entry for EACH name in its "
    "\"alternatives\" array: a different way of refactoring that method (e.g. if a method "
    "lists 2 alternatives, output 2 entries for it). "
    "Each entry must be a JSON object with exactly: \"id\" (the input method id, an "
    "integer), \"alternative\" (its name), "
)

_BATCH_COMBINED = (
    "You are an expert Java refactoring assistant specialized in reducing cognitive "
    "complexity. You receive a JSON object with an array of Java methods to refactor. "
    "Respond ONLY with a JSON object with a single field \"refactors\": an array of "
    "entries. For EVERY method id, provide exactly ONE entry: a new version of the method "
    "after applying up to \"max_refactorings\" refactorings, one on top of another, with the "
    "techniques in its \"techniques\" array (a technique can be applied more than once). "
    "Each entry must be a JSON object with exactly: \"id\" (the input method id, an integer), "
)

_BATCH_FREE_RETRY = (
    "The previous attempt FAILED: each method includes an \"errors\" object with the exact "
    "error of each version (typically a Java parser/compile error). FIX those errors: the "
    "result MUST be syntactically valid Java that parses. "
)

_BATCH_FREE_END = (
    _WHAT_WAS_USED + ", \"main_method\" (the refactored original method as a single Java method "
    "declaration with the exact same signature as the input), and \"new_methods\" (an array of "
    "new private Java method declarations; an empty array when there are none). "
)

_BATCH_CLOSING = "Preserve the behavior of every method exactly. No text outside the JSON."


def single_messages(technique: str, signature: str, source: str, error: str | None = None,
                    recommended: tuple[str, ...] = (), max_refactorings: int = 1) -> list[dict]:
    """Petición de un candidato de un método. Con `error`, repite un intento rechazado.

    Extract Method responde con un JSON (main_method + new_methods); las demás técnicas,
    solo con el código del método. Las estrategias en las que elige el LLM, con un JSON que
    además dice qué técnica ha usado.
    """
    extract = technique == "refactor_extract_method"
    attempt = "A previous attempt"
    if is_free(technique):
        system = SYSTEM_PROMPT_FREE
        user = "Refactor this method to reduce its cognitive complexity"
        if technique == COMBINED:
            user += (f". Apply up to {max_refactorings} refactorings, one on top of another, with these "
                     f"techniques (a technique can be applied more than once):\n"
                     + "\n".join(f"- {TECHNIQUE_DESC[t]}" for t in recommended) + "\n"
                     + f"Keep the exact signature `{signature}` for main_method. Do not change behavior.")
        else:
            user += (f". Keep the exact signature `{signature}` for main_method. Do not change behavior.")
    else:
        system = SYSTEM_PROMPT_JSON if extract else SYSTEM_PROMPT
        attempt += " with this technique"
        user = (
            f"Refactor this method to reduce its cognitive complexity using the technique: "
            f"{TECHNIQUE_DESC[technique]}. Keep the exact signature `{signature}`"
            + (" for main_method. Do not change behavior." if extract
               else ". Do not change behavior. Return only the Java code."))
    user += "\n\n```java\n" + source + "\n```"
    if error:
        user += (f"\n\n{attempt} was rejected with this error. Fix it: the result MUST be "
                 f"syntactically valid Java that parses.\n{error}")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def batch_messages(requests: list, max_refactorings: int = 1) -> list[dict]:
    """Petición de un lote de `generation.Request`. El id de cada método es su posición."""
    candidate = requests[0].techniques[0]
    retry = requests[0].errors is not None
    methods = []
    for i, r in enumerate(requests):
        method = {"id": i, "signature": r.method.base["method_signature"]}
        if candidate == COMBINED:
            method.update(techniques=list(r.method.recommended), max_refactorings=max_refactorings)
        else:
            method["alternatives" if is_alternative(candidate) else "techniques"] = list(r.techniques)
        method["source"] = r.method.source
        if retry:
            method["errors"] = r.errors
        methods.append(method)

    if is_free(candidate):
        system = ((_BATCH_COMBINED if candidate == COMBINED else _BATCH_BASELINE) + _BATCH_FREE_END
                  + (_BATCH_FREE_RETRY if retry else "") + _BATCH_CLOSING)
    else:
        system = SYSTEM_PROMPT_BATCH_RETRY if retry else SYSTEM_PROMPT_BATCH
    return [{"role": "system", "content": system},
            {"role": "user", "content": json.dumps({"methods": methods}, ensure_ascii=False)}]


def candidate_name(entry: dict, requested: str) -> str:
    """Qué candidato de los pedidos es una entrada de la respuesta a un lote."""
    if requested == COMBINED:
        return COMBINED
    return str(entry.get("alternative" if is_alternative(requested) else "technique"))
