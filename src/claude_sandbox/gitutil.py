"""Git helpers. Every git command cs runs against a project (or its copy) is hardened so a
hostile repo config can't run code on the host."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Optional, Sequence

from . import config, exe


def safe_flags() -> list[str]:
    """Always-on hardening. The `git://` protocol is NOT allowed here (see GIT_DAEMON_FLAGS)."""
    return [
        "-c", f"core.hooksPath={config.no_hooks_dir()}",
        "-c", "core.fsmonitor=false",
        "-c", "protocol.allow=never",
        "-c", "protocol.file.allow=always",
        "-c", "fetch.recurseSubmodules=false",
        "-c", "submodule.recurse=false",
    ]


# For fetches of data the agent influences: verify every object, never touch submodules.
FETCH_FLAGS = ["-c", "transfer.fsckObjects=true", "-c", "fetch.fsckObjects=true"]
FETCH_ARGS = ["--no-recurse-submodules", "--no-write-fetch-head"]
# Only the fetch from the sandbox's git daemon may use the git protocol.
GIT_DAEMON_FLAGS = ["-c", "protocol.git.allow=always"]


def git(path: Path, *args: str, check: bool = False, flags: Sequence[str] = (),
        ceiling: Path | None = None) -> subprocess.CompletedProcess:
    """Run git -C path. `ceiling`: git must not look for a repository above this directory
    (so a missing copy never resolves to a parent repo, e.g. a dotfiles repo in ~)."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if ceiling is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
    return subprocess.run([exe.require("git"), *safe_flags(), *flags, "-C", str(path), *args], text=True,
                          encoding="utf-8", errors="replace", capture_output=True, check=check, env=env)


def repo_root(path: Path) -> Optional[Path]:
    r = git(path, "rev-parse", "--show-toplevel")
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 and r.stdout.strip() else None


def current_branch(path: Path, ceiling: Path | None = None) -> Optional[str]:
    """Short name of the checked-out branch, or None when HEAD is detached."""
    r = git(path, "symbolic-ref", "-q", "HEAD", ceiling=ceiling)
    ref = r.stdout.strip()
    return ref[len("refs/heads/"):] if r.returncode == 0 and ref.startswith("refs/heads/") else None


def has_commits(path: Path) -> bool:
    return git(path, "rev-parse", "--verify", "-q", "HEAD").returncode == 0
