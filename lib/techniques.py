"""Las cinco técnicas de refactorización (columna del dataset y nombre) y lo que se pide al
LLM en cada estrategia (ver docs/refactoring-strategies.md)."""

NAMES = {
    "refactor_extract_method": "Extract Method",
    "refactor_collapse_ifs_with_and": "Colapsar if con &&",
    "refactor_lambda_map": "Lambda Map",
    "refactor_lambda_filter_map": "Lambda Filter + Map",
    "refactor_lambda_reduce": "Lambda Reduce",
}
TARGETS = list(NAMES)

COMBINED = "combined"            # un candidato con varias técnicas
_ALTERNATIVE = "alternative_"    # candidatos del baseline, sin técnica indicada


def candidates_to_request(strategy: str, recommended: tuple[str, ...]) -> tuple[str, ...]:
    """Candidatos que se piden de un método. Con `recommended`, uno por técnica; en las demás
    estrategias ocupan su lugar estos nombres, que no son una técnica."""
    if strategy == "baseline":
        return tuple(f"{_ALTERNATIVE}{i}" for i in range(1, len(recommended) + 1))
    return (COMBINED,) if strategy == "combined" else recommended


def is_alternative(technique: str | None) -> bool:
    return str(technique).startswith(_ALTERNATIVE)


def is_free(technique: str | None) -> bool:
    """Si es el LLM el que dice qué técnicas ha usado (`declared_technique` en el log)."""
    return technique == COMBINED or is_alternative(technique)
