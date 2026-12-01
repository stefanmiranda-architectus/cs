"""Thin wrapper around the `sbx` (Docker Sandboxes) CLI."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


class SbxError(RuntimeError):
    pass


def require() -> str:
    path = shutil.which("sbx")
    if not path:
        raise SbxError("'sbx' (Docker Sandboxes CLI) not found on PATH")
    return path


def run(*args: str, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    require()
    proc = subprocess.run(["sbx", *args], text=True, capture_output=capture)
    if check and proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip() if capture else ""
        raise SbxError(f"sbx {' '.join(args)} failed" + (f": {msg}" if msg else ""))
    return proc


def run_json(*args: str):
    out = run(*args, "--json", capture=True).stdout
    try:
        return json.loads(out or "null")
    except ValueError as e:
        raise SbxError(f"unexpected output from sbx {' '.join(args)}: {e}") from e


def exec_(*args: str) -> None:
    """Hand the terminal to sbx (for interactive sessions)."""
    exe = require()
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        # os.exec* on Windows spawns a child and exits, which breaks the interactive
        # console and Ctrl+C; run sbx as a child and pass its exit code through.
        try:
            rc = subprocess.run([exe, *args]).returncode
        except KeyboardInterrupt:
            rc = 130
        sys.exit(rc)
    os.execvp(exe, [exe, *args])


@dataclass
class Sandbox:
    name: str
    status: str
    workspaces: list[str]


def list_sandboxes() -> list[Sandbox]:
    data = run_json("ls") or []
    try:
        return [Sandbox(str(d["name"]), str(d.get("status", "")), list(d.get("workspaces") or []))
                for d in data]
    except (TypeError, KeyError) as e:
        raise SbxError(f"unexpected JSON from `sbx ls`: {e}") from e


def get(name: str) -> Sandbox | None:
    return next((s for s in list_sandboxes() if s.name == name), None)


def _same_path(a: str, b: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(str(b))
    except OSError:
        return False


def name_for(path: Path) -> str:
    """Sandbox name for a project directory: reuse one already bound to this
    path, else claude-<dirname>, with a hash suffix if that name is taken."""
    path = path.resolve()
    boxes = list_sandboxes()
    for s in boxes:
        if any(_same_path(w, path) for w in s.workspaces[:1]):
            return s.name
    slug = re.sub(r"[^a-z0-9-]+", "-", path.name.lower()).strip("-")[:40] or "project"
    name = f"claude-{slug}"
    if any(s.name == name for s in boxes) or slug == "project":
        name += "-" + hashlib.sha256(str(path).encode()).hexdigest()[:6]
    return name


# ---- network policy -------------------------------------------------------

@dataclass
class Rule:
    id: str
    name: str
    decision: str
    resources: list[str]
    origin: str
    scope: str

    @property
    def from_kit(self) -> bool:
        return self.name.startswith("kit:")


def network_rules(sandbox: str | None = None) -> list[Rule]:
    args = ["policy", "ls"] + ([sandbox] if sandbox else [])
    data = run_json(*args) or {}
    out = []
    for r in data.get("rules", []) if isinstance(data, dict) else []:
        if r.get("resource_type") != "network":
            continue
        out.append(Rule(r.get("id", ""), r.get("name", ""), r.get("decision", ""), r.get("resources") or [],
                        r.get("origin", ""), r.get("scope", "")))
    return out


def allowed_in_scope(scope: str) -> set[str]:
    """Hosts already allowed by a rule in the given scope ('global' or 'sandbox:<name>')."""
    sandbox = scope.split(":", 1)[1] if scope.startswith("sandbox:") else None
    return {res for r in network_rules(sandbox)
            if r.decision == "allow" and r.scope == scope
            for res in r.resources}


def allow(host: str, sandbox: str | None = None) -> None:
    """Add one allow rule per host (so it can later be removed on its own)."""
    args = ["policy", "allow", "network"] + (["--sandbox", sandbox] if sandbox else []) + ["--", host]
    run(*args, capture=True)


def disallow(host: str, sandbox: str | None = None) -> None:
    args = ["policy", "rm", "network", "--resource", host, "-f"] + (["--sandbox", sandbox] if sandbox else [])
    run(*args, capture=True)


# ---- secrets ---------------------------------------------------------------

def secret_names(scope: str | None = None) -> set[tuple[str, str]]:
    """(scope, service name) pairs of stored service secrets."""
    args = ["secret", "ls"] + (["--sandbox", scope] if scope else [])
    data = run_json(*args) or {}
    return {(str(s.get("scope", "")), str(s.get("name", "")))
            for s in (data.get("secrets") or []) if isinstance(s, dict)}
