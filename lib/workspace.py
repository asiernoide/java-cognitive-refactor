"""
Workspace de refactor: copias de trabajo de los proyectos en out/ (WORK_DIR).
Cada proyecto se clona localmente; el refactor se aplica sobre la copia y
projects/ queda intacto. Uso: ensure_workspace, git_restore, git_commit.

Con `fresh=True` la copia se vuelve a crear desde projects/. Los refactors que tuviera
no se pierden: quedan en una rama `previa/<fecha>` de la copia nueva.
"""

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

WORK_DIR = os.getenv("WORK_DIR", "out")


# Autor de los commits del bucle, fijado por comando para no depender de la
# configuración git de la máquina.
_IDENTITY = ["-c", "user.name=tfm-refactor", "-c", "user.email=tfm@local"]


def _rmtree(path: Path) -> None:
    """Borra un árbol aunque tenga ficheros de solo lectura (objetos de git en Windows)."""
    def make_writable(func, p, _error):
        os.chmod(p, stat.S_IRWXU)
        func(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=make_writable)
    else:
        shutil.rmtree(path, onerror=make_writable)


def _has_commits(repo: Path) -> bool:
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
    )
    return r.returncode == 0


def _git_init_and_initial_commit(repo: Path) -> None:
    """Git init + commit inicial para poder restaurar copias sin historial previo."""
    subprocess.run(["git", "init"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", *_IDENTITY, "commit", "-m", "initial snapshot (sin historial previo)"],
        cwd=str(repo),
        check=True,
    )


def _create_copy(proj: Path, dst: Path) -> None:
    """Crea la copia de trabajo de un proyecto (clon local o copia literal + git init)."""
    if (proj / ".git").exists() and _has_commits(proj):
        print(f"Clonando {proj.name} -> {dst}")
        subprocess.run(["git", "clone", "--local", str(proj), str(dst)], check=True)
    else:
        print(f"[WARN] {proj.name} sin historial git; copia literal + git init")
        shutil.copytree(proj, dst)
        _git_init_and_initial_commit(dst)


def _has_refactors(repo: Path) -> bool:
    r = subprocess.run(["git", "-C", str(repo), "log", "--author=tfm-refactor",
                        "--grep=^refactor: ", "-1", "--format=%H"],
                       capture_output=True, text=True)
    return bool(r.stdout.strip())


def _recreate_copy(proj: Path, dst: Path) -> None:
    """Vuelve a crear la copia desde el proyecto y conserva sus refactors en una rama."""
    old = dst.with_name(f"{dst.name}.anterior")
    if old.exists():
        _rmtree(old)
    dst.rename(old)
    _create_copy(proj, dst)
    if _has_commits(old):
        refs = ["+refs/heads/previa/*:refs/heads/previa/*"]
        if _has_refactors(old):
            branch = f"previa/{time.strftime('%Y%m%d-%H%M%S')}"
            refs.append(f"+HEAD:refs/heads/{branch}")
            print(f"[fresh] {proj.name}: los refactors anteriores quedan en la rama {branch}")
        subprocess.run(["git", "-C", str(dst), "fetch", "--quiet", "--no-tags",
                        str(old.resolve()), *refs], check=True)
    _rmtree(old)


def ensure_workspace(projects_dir: str, work_dir: str | None = None,
                     only: list[str] | set[str] | None = None,
                     fresh: bool = False) -> list[tuple[str, Path]]:
    """Clona (o reutiliza) cada proyecto en work_dir. `only` limita a unos proyectos y
    `fresh` vuelve a crear las copias desde el proyecto original, sin los refactors de
    ejecuciones anteriores. Devuelve [(nombre, ruta), ...]."""
    projects_dir = Path(projects_dir)
    work_dir = Path(work_dir or WORK_DIR)
    work_dir.mkdir(parents=True, exist_ok=True)

    if not projects_dir.is_dir():
        raise FileNotFoundError(f"No existe el directorio de proyectos: {projects_dir}")

    only_set = set(only) if only else None
    result = []
    for proj in sorted(p for p in projects_dir.iterdir() if p.is_dir()):
        if only_set is not None and proj.name not in only_set:
            continue
        dst = work_dir / proj.name

        # Reutilizar si la copia ya es válida (con git y contenido)
        if dst.exists() and (dst / ".git").exists() and _has_commits(dst):
            if fresh:
                _recreate_copy(proj, dst)
            result.append((proj.name, dst))
            continue

        if dst.exists():
            print(f"[WARN] {dst} inválida; se elimina y se vuelve a crear")
            _rmtree(dst)

        _create_copy(proj, dst)
        result.append((proj.name, dst))
    return result


def git_restore(work_dir: str | Path, relative_file: str) -> None:
    """Restaura un archivo de la copia de trabajo a su último commit."""
    rel = relative_file.replace("\\", "/")  # git acepta '/' en Windows
    subprocess.run(["git", "restore", "--", rel], cwd=str(work_dir), check=True)


def git_commit(work_dir: str | Path, message: str) -> None:
    """Commitea todos los cambios de la copia de trabajo (commit local).

    La identidad se fija por comando (igual que en el commit inicial) para que
    no dependa de la configuración git global de la máquina.
    """
    subprocess.run(["git", "add", "-A"], cwd=str(work_dir), check=True)
    subprocess.run(["git", *_IDENTITY, "commit", "-m", message], cwd=str(work_dir), check=True)


if __name__ == "__main__":
    pairs = ensure_workspace(os.getenv("PROJECTS_DIR", "projects"))
    print(f"\nWorkspace listo ({len(pairs)} proyectos) en {WORK_DIR}:")
    for name, path in pairs:
        print(f"  {name}: {path}")