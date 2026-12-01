"""Locating external programs (git, sbx, docker, gitleaks).

Each program is resolved once to an absolute path, using a PATH without relative entries
("", ".", the current directory). A planted `git.exe` / `sbx.exe` in the project directory
(Windows searches the CWD first) therefore can't be picked up, and every call uses the
resolved absolute path.
"""

from __future__ import annotations

import os
import shutil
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


def find(name: str) -> str | None:
    """Absolute path of `name`, or None. Resolved once per process."""
    if name not in _cache:
        found = shutil.which(name, path=search_path())
        if found:
            try:
                if _norm(str(Path(found).parent)) == _norm(os.getcwd()):
                    found = None  # found through the current directory: not trusted
            except OSError:
                pass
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
