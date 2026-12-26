"""Las cinco técnicas de refactorización (columna del dataset y nombre) y las alternativas
libres del baseline."""

NAMES = {
    "refactor_extract_method": "Extract Method",
    "refactor_collapse_ifs_with_and": "Colapsar if con &&",
    "refactor_lambda_map": "Lambda Map",
    "refactor_lambda_filter_map": "Lambda Filter + Map",
    "refactor_lambda_reduce": "Lambda Reduce",
}
TARGETS = list(NAMES)

_ALTERNATIVE = "alternative_"


def alternatives(count: int) -> tuple[str, ...]:
    """Candidatos del baseline: ocupan el lugar de las técnicas, pero no dicen cuál usar."""
    return tuple(f"{_ALTERNATIVE}{i}" for i in range(1, count + 1))


def is_alternative(technique: str | None) -> bool:
    return str(technique).startswith(_ALTERNATIVE)
