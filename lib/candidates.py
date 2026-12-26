"""
Medición de un candidato: se mira qué métodos cambian en el fichero al insertarlo. Se hace
en memoria, sin escribir en la copia de trabajo.

La complejidad de un candidato es la de TODO el código que añade: el método
refactorizado más los métodos nuevos, sea cual sea la técnica. Se compara la lista de
métodos del fichero antes y después de insertarlo, así que da igual si los métodos
nuevos llegan en `new_methods` o dentro del propio código del método principal.
"""

from collections import Counter

from lib import ast_analyzer as ast
from lib.java_source import JavaFile, looks_like_java_method

METRICS = {"cc": "cognitive_complexity", "cyclo": "cyclomatic_complexity",
           "loc": "loc", "invocations": "method_invocations"}


class InvalidCandidate(Exception):
    """El candidato no se puede medir o altera el resto del fichero (motivo en el mensaje)."""


def method_id(m: dict) -> tuple[str, str]:
    """Identidad de un método dentro de su fichero: clase contenedora y firma."""
    return m.get("enclosing_class") or "", m["method_signature"]


def find_method(methods: list[dict], target: tuple[str, str]) -> dict | None:
    """El método con esa identidad, o None si no está o no es único."""
    found = [m for m in methods if method_id(m) == target]
    return found[0] if len(found) == 1 else None


def _name(identity: tuple[str, str]) -> str:
    enclosing, signature = identity
    return f"{enclosing}.{signature}" if enclosing else signature


def measure(before: list[dict], after: list[dict], target: tuple[str, str],
            declared_helpers: int = 0) -> dict:
    """Métricas del candidato a partir de los métodos del fichero antes y después.

    `target` identifica el método refactorizado y `declared_helpers` es el número de
    métodos nuevos que el LLM dice devolver. Lanza InvalidCandidate si el método pierde
    su firma o queda repetido, si desaparece otro método del fichero, si un método nuevo
    ya existía en su clase o si alguno de los declarados no se puede medir.
    """
    old, new = Counter(map(method_id, before)), Counter(map(method_id, after))

    if new[target] == 0:
        raise InvalidCandidate(f"no se encuentra el método {_name(target)}: cambió la firma")
    if new[target] > 1:
        raise InvalidCandidate(f"el candidato declara {_name(target)} más de una vez")
    lost = old - new
    if lost:
        raise InvalidCandidate("el candidato elimina otros métodos del fichero: "
                               + ", ".join(sorted(map(_name, lost))))
    repeated = [i for i, n in new.items() if n > max(1, old[i])]
    if repeated:
        raise InvalidCandidate("el candidato añade métodos que ya existen en la clase: "
                               + ", ".join(sorted(map(_name, repeated))))

    main = find_method(after, target)
    helpers = [m for m in after if method_id(m) not in old]
    if len(helpers) < declared_helpers:
        raise InvalidCandidate(f"no se pueden medir todos los métodos nuevos: se declaran "
                               f"{declared_helpers} y en el fichero aparecen {len(helpers)}")

    result = {"new_method_count": len(helpers)}
    for short, metric in METRICS.items():
        extracted = sum(int(m[metric]) for m in helpers)
        result[f"main_{short}"] = int(main[metric])
        result[f"extracted_{short}"] = extracted
        result[short] = int(main[metric]) + extracted
    result["max_cc"] = max(int(m["cognitive_complexity"]) for m in (main, *helpers))
    result["helpers"] = [method_id(m) for m in helpers]
    return result


def insert(file: JavaFile, target: tuple[str, str], main_code: str,
           new_methods: list[str]) -> tuple[JavaFile, dict]:
    """El fichero con el candidato insertado y sus métricas. No escribe nada.

    La CC y la ciclomática son el TOTAL del código que añade: el método principal más todos
    los métodos nuevos, con cualquier técnica. Así, mover la complejidad a otro método no
    cuenta como reducirla. Lanza InvalidCandidate si el candidato no vale.
    """
    if not isinstance(main_code, str) or not isinstance(new_methods, list) \
            or not all(isinstance(m, str) for m in new_methods):
        raise InvalidCandidate("la respuesta del LLM no tiene el formato pedido")
    if not looks_like_java_method(main_code):
        raise InvalidCandidate("salida del LLM vacía o demasiado corta")

    try:
        before = ast.analyze_source(file.text)
    except ast.AnalyzerError as e:
        raise InvalidCandidate(f"no se puede leer el fichero de la copia de trabajo: {e}") from e
    current = find_method(before, target)
    if current is None:
        raise InvalidCandidate("no se encuentra el método en la copia de trabajo")
    changed = file.with_candidate(current, main_code, new_methods)
    try:
        after = ast.analyze_source(changed.text)
    except ast.AnalyzerError as e:
        raise InvalidCandidate(f"no parsea: {e}") from e
    return changed, measure(before, after, target, declared_helpers=len(new_methods))
