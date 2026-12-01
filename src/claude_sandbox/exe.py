"""Locating external programs (git, sbx, docker, gitleaks).

Each program is resolved once to an absolute path, using a PATH without relative entries
("", ".", the current directory). A planted `git.exe` / `sbx.exe` in the project directory
(Windows searches the CWD first) therefore can't be picked up, and every call uses the
resolved absolute path.
"""

from __future__ import annotations

import os
from pathlib import Path

# Windows: stop CreateProcess / cmd from searching the current directory for executables.
os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"

_cache: dict[str, str | None] = {}


def init() -> None:
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def search_path() -> str:
    """$PATH without empty / relative entries and without the current directory."""
    try:
        cwd = _norm(os.getcwd())
    except OSError:
        cwd = None
    keep = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or entry == "." or not os.path.isabs(entry):
            continue
        if cwd is not None and _norm(entry) == cwd:
            continue
        keep.append(entry)
    return os.pathsep.join(keep)


def _candidates(name: str) -> list[str]:
    if os.name != "nt":
        return [name]
    exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    if any(name.lower().endswith(e.lower()) for e in exts):
        return [name]
    return [name + e for e in exts]


def _search(name: str) -> str | None:
    # Our own PATH walk instead of shutil.which: before Python 3.12, which() on Windows
    # always looks in the current directory first, even with an explicit path=.
    for d in search_path().split(os.pathsep):
        if not d or not os.path.isabs(d):
            continue  # "" would mean the current directory
        for cand in _candidates(name):
            p = os.path.join(d, cand)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return None


def find(name: str) -> str | None:
    """Absolute path of `name`, or None. Resolved once per process."""
    if name not in _cache:
        found = _search(name)
        _cache[name] = str(Path(found).absolute()) if found else None
    return _cache[name]


def reset() -> None:
    """Forget resolved paths (tests)."""
    _cache.clear()


def require(name: str) -> str:
    path = find(name)
    if not path:
        raise FileNotFoundError(f"'{name}' not found on PATH")
    return path
