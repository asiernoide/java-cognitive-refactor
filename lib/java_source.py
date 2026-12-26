"""Lectura y edición de ficheros Java: conserva la codificación y los saltos de línea."""

import io
import re
from pathlib import Path


def read_lines(path: Path) -> tuple[list[str], str]:
    """Líneas del fichero, cada una con su salto original, y su codificación.

    Solo cuentan como salto \\n, \\r\\n y \\r, igual que para JavaParser: con otros
    separadores (p. ej. un salto de página) los números de línea no coincidirían.
    """
    raw = path.read_bytes()
    try:
        text, encoding = raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, encoding = raw.decode("latin-1"), "latin-1"
    return list(io.StringIO(text, newline="")), encoding


def write_lines(path: Path, lines: list[str], encoding: str) -> None:
    """Escribe las líneas tal cual. Un carácter que no existe en la codificación del fichero
    se escribe como escape Unicode de Java."""
    path.write_bytes("".join(lines).encode(encoding, "backslashreplace"))


def line_ending(line: str) -> str:
    return line[len(line.rstrip("\r\n")):] or "\n"


def clean_code(content: str) -> str:
    """Quita los fences de Markdown que envuelven el código. No toca el código: si viene
    incompleto, lo rechazará el parser."""
    code = content.strip()
    if code.startswith("```"):
        code = code.split("```", 2)[1] if code.count("```") >= 2 else code[3:]
    code = code.strip()
    # Quitar líneas sueltas de fence (p.ej. "java") que algunos modelos dejan
    lines = code.split("\n")
    while lines and (not lines[0].strip() or lines[0].strip().lower() == "java"):
        lines.pop(0)
    return "\n".join(lines).strip()


def reindent(code: str, base_indent: str) -> list[str]:
    """Normaliza la indentación del bloque devuelto por el LLM usando como
    referencia relativa la indentación de la primera línea no vacía (la firma
    del método), y la re-posiciona a la indentación base del método original."""
    raw = code.strip("\n")
    lines = raw.split("\n")
    first = next((i for i, l in enumerate(lines) if l.strip()), 0)
    decl_indent = len(lines[first]) - len(lines[first].lstrip())
    out = []
    for l in lines:
        if l.strip():
            rel = max(0, (len(l) - len(l.lstrip())) - decl_indent)
            out.append(base_indent + " " * rel + l.strip())
        else:
            out.append("")
    return out


def apply_candidate(full_path: Path, base: dict, main_code: str, new_methods: list[str]) -> bool:
    """Reemplaza el método original por main_code e inserta new_methods (si hay)
    justo después del método, dentro de la clase. Devuelve True si se aplicó."""
    start, end = base["method_start_line"], base["method_end_line"]
    lines, encoding = read_lines(full_path)
    if start < 1 or end > len(lines):
        return False
    eol = line_ending(lines[start - 1])
    base_indent = re.match(r"^[ \t]*", lines[start - 1]).group(0)
    block = reindent(main_code, base_indent)

    replacement = [l + eol for l in block]
    for nm in new_methods or []:
        nm_block = reindent(nm, base_indent)
        replacement.append(eol)  # línea en blanco separadora
        replacement.extend(l + eol for l in nm_block)

    lines[start - 1:end] = replacement
    write_lines(full_path, lines, encoding)
    return True


def extract_source(full_path: Path, base: dict) -> str:
    lines, _encoding = read_lines(full_path)
    start, end = base["method_start_line"], base["method_end_line"]
    return "".join(line.rstrip("\r\n") + "\n" for line in lines[start - 1:end])


def looks_like_java_method(code: str) -> bool:
    """Guard: rechaza salidas vacías o que no parecen un método Java."""
    stripped = (code or "").strip()
    return len(stripped) >= 20 and "(" in stripped and "{" in stripped
