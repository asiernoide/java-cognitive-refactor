"""Lectura y edición de ficheros Java: conserva la codificación y los saltos de línea."""

import codecs
import io
import re
from dataclasses import dataclass
from pathlib import Path


def _java_escape(error: UnicodeError) -> tuple[str, int]:
    r"""Escape Unicode de Java (\uXXXX) de lo que no existe en la codificación del fichero."""
    units = error.object[error.start:error.end].encode("utf-16-be", "surrogatepass").hex()
    return "".join(f"\\u{units[i:i + 4]}" for i in range(0, len(units), 4)), error.end


codecs.register_error("java-escape", _java_escape)


@dataclass(frozen=True)
class JavaFile:
    """Contenido de un fichero Java en memoria. Editarlo devuelve otro; nada se escribe
    hasta llamar a `write`."""
    text: str
    encoding: str

    @classmethod
    def read(cls, path: Path) -> "JavaFile":
        raw = path.read_bytes()
        try:
            return cls(raw.decode("utf-8"), "utf-8")
        except UnicodeDecodeError:
            return cls(raw.decode("latin-1"), "latin-1")

    def write(self, path: Path) -> None:
        path.write_bytes(self.text.encode(self.encoding, "java-escape"))

    def _lines(self) -> list[str]:
        """Líneas con su salto original.

        Solo cuentan como salto \\n, \\r\\n y \\r, igual que para JavaParser: con otros
        separadores (p. ej. un salto de página) los números de línea no coincidirían.
        """
        return list(io.StringIO(self.text, newline=""))

    def source_of(self, method: dict) -> str:
        """Código de un método, con saltos \\n."""
        lines = self._lines()[method["method_start_line"] - 1:method["method_end_line"]]
        return "".join(line.rstrip("\r\n") + "\n" for line in lines)

    def with_candidate(self, method: dict, main_code: str, new_methods: list[str]) -> "JavaFile":
        """El fichero con main_code en lugar del método y new_methods (si hay) justo
        después, dentro de la clase."""
        lines = self._lines()
        start, end = method["method_start_line"] - 1, method["method_end_line"]
        eol = lines[start][len(lines[start].rstrip("\r\n")):] or "\n"
        indent = re.match(r"^[ \t]*", lines[start]).group(0)

        replacement = [line + eol for line in reindent(main_code, indent)]
        for new in new_methods:
            replacement.append(eol)  # línea en blanco separadora
            replacement.extend(line + eol for line in reindent(new, indent))
        text = "".join([*lines[:start], *replacement, *lines[end:]])
        # Tal como quedaría en disco, con los caracteres que no caben ya escapados
        return JavaFile(text.encode(self.encoding, "java-escape").decode(self.encoding), self.encoding)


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


def looks_like_java_method(code: str) -> bool:
    """Guard: rechaza salidas vacías o que no parecen un método Java."""
    stripped = (code or "").strip()
    return len(stripped) >= 20 and "(" in stripped and "{" in stripped
