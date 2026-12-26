"""
Workspace de refactor: copias de trabajo de los proyectos en out/ (WORK_DIR).
Cada proyecto se clona localmente; el refactor se aplica sobre la copia y
projects/ queda intacto. Uso: ensure_workspace, clean_leftovers, git_restore, git_commit.

La copia refleja el árbol de trabajo del proyecto, que es lo que escanea main.py, y no
solo su último commit: los cambios sin commitear se añaden en un commit propio.

Con `fresh=True` la copia se vuelve a crear desde projects/. Los refactors que tuviera
no se pierden: quedan en una rama `previa/<fecha>` de la copia nueva.
"""

import itertools
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from lib import config


# Autor de los commits del bucle, fijado por comando para no depender de la
# configuración git de la máquina.
IDENTITY = ["-c", "user.name=tfm-refactor", "-c", "user.email=tfm@local"]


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
        ["git", *IDENTITY, "commit", "-m", "initial snapshot (sin historial previo)"],
        cwd=str(repo),
        check=True,
    )


def _uncommitted_paths(proj: Path) -> list[str]:
    """Ficheros cuyo contenido no está en el último commit del proyecto.

    Incluye los .java ignorados por git (p. ej. código generado): el analizador también
    los escanea.
    """
    out = subprocess.run(["git", "-C", str(proj), "status", "--porcelain", "-z",
                          "--no-renames", "--untracked-files=all", "--ignored"],
                         capture_output=True, check=True).stdout
    entries = [os.fsdecode(e) for e in out.split(b"\0") if e]
    return [e[3:] for e in entries if not e.startswith("!!") or e.endswith(".java")]


def _copy_uncommitted_changes(proj: Path, dst: Path) -> None:
    """Lleva a un clon los cambios sin commitear del proyecto, en un commit propio."""
    copied = []
    for rel in _uncommitted_paths(proj):
        source, target = proj / rel, dst / rel
        if source.is_dir():
            print(f"[AVISO] {proj.name}: {rel} es un submódulo u otro repositorio git y no se "
                  f"copia; sus métodos se registrarán como no_file")
            continue
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        elif target.is_file():
            target.unlink()
        copied.append(rel)
    if not copied:
        return
    # Por stdin: la lista puede no caber en la línea de comandos de Windows
    subprocess.run(["git", "update-index", "--add", "--remove", "--replace", "-z", "--stdin"],
                   cwd=str(dst), check=True, input=b"\0".join(map(os.fsencode, copied)))
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(dst))
    if staged.returncode == 0:
        return
    print(f"[AVISO] {proj.name} tiene {len(copied)} ficheros con cambios sin commitear; la copia "
          f"los incluye en un commit aparte")
    subprocess.run(["git", *IDENTITY, "commit", "--quiet", "-m",
                    "snapshot: cambios sin commitear del proyecto escaneado"],
                   cwd=str(dst), check=True)


def _create_copy(proj: Path, dst: Path) -> None:
    """Crea la copia de trabajo de un proyecto (clon local o copia literal + git init)."""
    if (proj / ".git").exists() and _has_commits(proj):
        print(f"Clonando {proj.name} -> {dst}")
        subprocess.run(["git", "clone", "--local", str(proj), str(dst)], check=True)
        _copy_uncommitted_changes(proj, dst)
    else:
        print(f"[WARN] {proj.name} sin historial git; copia literal + git init")
        shutil.copytree(proj, dst)
        _git_init_and_initial_commit(dst)


def _has_refactors(repo: Path) -> bool:
    r = subprocess.run(["git", "-C", str(repo), "log", "--author=tfm-refactor",
                        "--grep=^refactor: ", "-1", "--format=%H"],
                       capture_output=True, text=True)
    return bool(r.stdout.strip())


def _free_branch(repo: Path, name: str) -> str:
    """`name`, o `name-2`, `name-3`... si ya existe (dos --fresh en el mismo segundo)."""
    r = subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)",
                        "refs/heads/previa/"], capture_output=True, text=True, check=True)
    taken = r.stdout.split()
    candidates = itertools.chain([name], (f"{name}-{i}" for i in itertools.count(2)))
    return next(c for c in candidates if c not in taken)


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
            branch = _free_branch(old, f"previa/{time.strftime('%Y%m%d-%H%M%S')}")
            refs.append(f"+HEAD:refs/heads/{branch}")
            print(f"[fresh] {proj.name}: los refactors anteriores quedan en la rama {branch}")
        subprocess.run(["git", "-C", str(dst), "fetch", "--quiet", "--no-tags",
                        str(old.resolve()), *refs], check=True)
    _rmtree(old)


def ensure_workspace(projects_dir: str | Path, work_dir: str | Path,
                     only: list[str] | set[str] | None = None,
                     fresh: bool = False) -> list[tuple[str, Path]]:
    """Clona (o reutiliza) cada proyecto en work_dir. `only` limita a unos proyectos y
    `fresh` vuelve a crear las copias desde el proyecto original, sin los refactors de
    ejecuciones anteriores. Devuelve [(nombre, ruta), ...]."""
    projects_dir = Path(projects_dir)
    work_dir = Path(work_dir)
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


def git_commit(work_dir: str | Path, message: str, relative_file: str) -> None:
    """Commitea un fichero de la copia de trabajo, y nada más (commit local).

    Lo que haya dejado la suite del proyecto (target/, informes...) no entra en el commit.
    La identidad se fija por comando (igual que en el commit inicial) para que
    no dependa de la configuración git global de la máquina.
    """
    rel = relative_file.replace("\\", "/")
    subprocess.run(["git", *IDENTITY, "commit", "-m", message, "--", rel],
                   cwd=str(work_dir), check=True)


def clean_leftovers(work_dir: str | Path) -> list[str]:
    """Quita los restos de una ejecución interrumpida y devuelve qué había.

    Restaura los ficheros modificados y borra los no rastreados. Los ignorados por git
    se conservan (p. ej. target/, para no recompilar el proyecto).
    """
    if not (Path(work_dir) / ".git").exists():
        raise FileNotFoundError(f"{work_dir} no es una copia de trabajo con git")
    git = ["git", "-C", str(work_dir)]
    status = subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=True).stdout.splitlines()
    if status:
        subprocess.run([*git, "restore", "--staged", "--worktree", "."], check=True)
        subprocess.run([*git, "clean", "-fd", "--quiet"], check=True)
    return status


if __name__ == "__main__":
    cfg = config.load()
    pairs = ensure_workspace(cfg.projects_dir, cfg.work_dir)
    print(f"\nWorkspace listo ({len(pairs)} proyectos) en {cfg.work_dir}:")
    for name, path in pairs:
        print(f"  {name}: {path}")
