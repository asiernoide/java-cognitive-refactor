"""
Regla de selección de candidatos del bucle de refactorización.

    S(c) = ΔCC(c) − λ · max(0, ΔCyclo(c)),   con ΔCC = CC_base − CC_c y ΔCyclo = Cyclo_c − Cyclo_base

Gana el candidato de mayor S; los empates se resuelven por menor ciclomática y,
después, al azar con el generador que se pase. El ganador solo se aplica si S > 0.

Son funciones puras (λ y el generador aleatorio son parámetros) para que el bucle y la
re-puntuación de logs (`lib/lambda_rescoring.py`) usen exactamente la misma regla.
"""

import random


def score(base_cc: int, base_cyclo: int, cc: int, cyclo: int, penalty: float) -> float:
    """S = ΔCC − λ·max(0, ΔCyclo): las bajadas de ciclomática no puntúan."""
    return (base_cc - cc) - penalty * max(0, cyclo - base_cyclo)


def method_rng(seed: int, key: tuple[str, str, int]) -> random.Random:
    """Generador para los desempates de un método (proyecto, fichero, línea).

    Depende solo de la semilla y del método, así que el desempate no cambia con el orden en
    que se procesen los métodos ni con el reparto entre workers.
    """
    project, file, start_line = key
    return random.Random(f"{seed}|{project}|{file}|{start_line}")


def select_best(candidates: list[dict], base_cc: int, base_cyclo: int, penalty: float,
                rng: random.Random) -> tuple[dict | None, float]:
    """Mejor candidato (`cc`, `cyclo`) por S y su S (0.0 si no hay candidatos).

    Anota en cada candidato su `score` redondeado a 3 decimales.
    """
    best = None
    best_key = None
    for c in candidates:
        s = score(base_cc, base_cyclo, c["cc"], c["cyclo"], penalty)
        c["score"] = round(s, 3)
        key = (-s, c["cyclo"], rng.random())
        if best_key is None or key < best_key:
            best_key = key
            best = c
    return best, (best or {}).get("score", 0.0)
