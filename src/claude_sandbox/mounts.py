"""Read-only project folders shown to a clone-mode sandbox (`cs mount`), e.g. test output in data/.

sbx can only attach extra folders when a sandbox is created, and refuses to mount one inside the
agent's clone. So each folder is mounted read-only at /mnt/cs/<folder> and the agent's checkout
gets a symlink <folder> -> /mnt/cs/<folder> (listed in the clone's .git/info/exclude, so git
ignores it). The folder must be gitignored in the project: it's host data, not part of the repo.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import config
from .gitutil import git

BASE = "/mnt/cs"
_PART = re.compile(r"[A-Za-z0-9._-]+")


class MountError(ValueError):
    pass


def mounts_file(project: Path) -> Path:
    return config.PROJECTS_DIR / f"{config._path_key(project)}.mounts"


def read(project: Path) -> list[str]:
    """The project's mounted folders, as relative POSIX paths (invalid lines are skipped)."""
    f = mounts_file(project)
    try:
        text = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as e:
        raise MountError(f"can't read {f}: {e}; fix or delete it") from e
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and valid_rel(line) and line not in out:
            out.append(line)
    return out


def write(project: Path, rels: list[str]) -> None:
    header = f"# Read-only folders of {config.comment_safe(project)} mounted into its sandbox (cs mount)\n"
    config.atomic_write(mounts_file(project), header + "".join(f"{r}\n" for r in rels))


def valid_rel(rel: str) -> bool:
    parts = rel.split("/")
    return all(_PART.fullmatch(p) and p not in {".", "..", ".git"} and not p.startswith("-") for p in parts)


def overlaps(a: str, b: str) -> bool:
    """Is one folder inside the other (or the same)?"""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def resolve(project: Path, arg: str | Path) -> str:
    """Check a folder argument (relative to the current directory, or absolute) and return it
    relative to the project. Raises MountError."""
    p = Path(arg).expanduser()
    real = (p if p.is_absolute() else Path.cwd() / p).resolve()
    if not real.is_dir():
        raise MountError(f"{real} is not a directory")
    try:
        rel = real.relative_to(project).as_posix()
    except ValueError:
        raise MountError(f"{real} is not inside the project {project}") from None
    if rel == ".":
        raise MountError("mount a folder inside the project, not the project itself")
    if not valid_rel(rel):
        raise MountError(f"'{rel}': folder names may only use letters, digits, '.', '_' and '-' "
                         "(not starting with '-', and not .git)")
    if git(project, "ls-files", "--", rel).stdout.strip():
        raise MountError(f"{rel}/ contains committed files; only gitignored folders can be mounted "
                         "(the agent already has what's committed)")
    if git(project, "check-ignore", "-q", "--", rel).returncode != 0:
        raise MountError(f"{rel}/ isn't gitignored; add `{rel}/` to .gitignore first, so its contents "
                         "never end up in a commit")
    return rel


def target(rel: str) -> str:
    return f"{BASE}/{rel}"


def spec(project: Path, rel: str) -> str:
    """The extra-workspace argument for `sbx create`: HOST:TARGET:ro. Checks the folder again first
    (it may have changed since `cs mount add`, e.g. been replaced by a symlink): it must still be a
    real, gitignored folder at exactly project/rel. Raises MountError."""
    if resolve(project, project / rel) != rel:
        raise MountError(f"{rel} is now a link to another folder; not mounting it")
    return f"{project / rel}:{target(rel)}:ro"


def applied(workspaces: list[str], rel: str) -> bool:
    """Is rel mounted in a sandbox, judging by its `sbx ls` workspaces (HOST:TARGET:ro entries)?"""
    return any(w.endswith(f":{target(rel)}:ro") for w in workspaces)


# Constant script run in the agent's checkout (`sbx exec` starts there); folder names come in as
# arguments. Links each mounted folder into the checkout and has git ignore the link. Prints
# "exists <rel>" when something else already sits at that path (it is left alone).
LINK_SCRIPT = (
    'ex=$(git rev-parse --git-path info/exclude) || exit 0; mkdir -p "$(dirname "$ex")"; '
    'for r in "$@"; do t="' + BASE + '/$r"; '
    'if [ -L "$r" ] && [ "$(readlink "$r")" = "$t" ]; then :; '
    'elif [ -e "$r" ] || [ -L "$r" ]; then echo "exists $r"; continue; '
    'else mkdir -p "$(dirname "$r")" && ln -s "$t" "$r" || { echo "failed $r"; continue; }; fi; '
    'grep -qxF "/$r" "$ex" 2>/dev/null || echo "/$r" >> "$ex"; done'
)
