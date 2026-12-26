"""
Cobertura de líneas con JaCoCo sin tocar la configuración del proyecto: el agente se activa
con JAVA_TOOL_OPTIONS, así que funciona igual con Maven, Gradle y Ant.
"""

import hashlib
import os
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = "0.8.14"
_REPOSITORY = "https://repo1.maven.org/maven2/org/jacoco"
_JARS = {
    f"org.jacoco.agent/{VERSION}/org.jacoco.agent-{VERSION}-runtime.jar":
        "3fb76eea65f81bd9415202bab34b6571728841dff1ab8e6bbe81adc2e299face",
    f"org.jacoco.cli/{VERSION}/org.jacoco.cli-{VERSION}-nodeps.jar":
        "811c7f8c6b358c5d68a8973cfa867f6892be7a671b697a4b13c4b447e6daf75c",
}

Lines = dict[str, dict[int, bool]]   # {«paquete/Fichero.java»: {línea: ejecutada}}


class CoverageError(RuntimeError):
    """No se puede medir la cobertura (motivo en el mensaje)."""


def _verified(path: Path, sha256: str) -> bool:
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha256


def get_jars(folder: Path) -> tuple[Path, Path]:
    """(agente, cli) de JaCoCo en `folder`; los descarga de Maven Central si no están."""
    folder.mkdir(parents=True, exist_ok=True)
    jars = []
    for name, sha256 in _JARS.items():
        path = folder / name.rsplit("/", 1)[1]
        if not _verified(path, sha256):
            try:
                with urllib.request.urlopen(f"{_REPOSITORY}/{name}", timeout=60) as response:
                    path.write_bytes(response.read())
            except OSError as e:
                raise CoverageError(f"no se pudo descargar {path.name}: {e}. Descárgalo a mano "
                                    f"en {folder}") from None
            if not _verified(path, sha256):
                path.unlink()
                raise CoverageError(f"{path.name} descargado no tiene el SHA-256 esperado")
        jars.append(path)
    return jars[0], jars[1]


def agent_environment(agent: Path, data: Path) -> dict[str, str]:
    """Variables que activan el agente en todas las JVM que arranque el build."""
    current = os.environ.get("JAVA_TOOL_OPTIONS", "")
    return {"JAVA_TOOL_OPTIONS": f'{current} "-javaagent:{agent}=destfile={data},append=true"'.strip()}


def class_folders(project: Path) -> list[Path]:
    """Carpetas con las clases de producción compiladas (Maven, Gradle o Ant)."""
    for patterns in (("**/target/classes", "**/build/classes/*/main"), ("build/classes",),
                     ("bin",), ("build",)):
        found = [p for pattern in patterns for p in sorted(project.glob(pattern)) if p.is_dir()]
        if found:
            return found
    return []


def read_lines(cli: Path, data: Path, project: Path) -> Lines:
    """Líneas con código de las clases del proyecto y si algún test las ejecuta."""
    roots = class_folders(project)
    if not data.is_file() or not roots:
        raise CoverageError("los tests no han dejado datos de cobertura")
    report = data.with_suffix(".xml")
    r = subprocess.run(["java", "-jar", str(cli), "report", str(data), "--xml", str(report),
                        *(arg for p in roots for arg in ("--classfiles", str(p)))],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise CoverageError(f"JaCoCo no pudo generar el informe: {r.stderr.strip()[-300:]}")
    return parse_report(report)


def parse_report(report: Path) -> Lines:
    lines: Lines = {}
    for package in ET.parse(report).iter("package"):
        for source in package.iter("sourcefile"):
            name = f"{package.get('name')}/{source.get('name')}".lstrip("/")
            found = lines.setdefault(name, {})
            for line in source.iter("line"):
                number = int(line.get("nr"))
                found[number] = found.get(number, False) or int(line.get("ci")) > 0
    return lines


def method_coverage(lines: Lines, file: str, start: int, end: int) -> float | None:
    """% de líneas con código del método que ejecutan los tests (None si no hay datos)."""
    source = next((found for name, found in lines.items() if file.endswith(f"/{name}") or file == name),
                  None)
    if source is None:
        return None
    own = [executed for number, executed in source.items() if start <= number <= end]
    return 100.0 * sum(own) / len(own) if own else None
