"""Thin wrapper around the `sbx` (Docker Sandboxes) CLI."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config, exe


class SbxError(RuntimeError):
    pass


def check_executable(path: str, windows: bool | None = None) -> str:
    """Refuse an sbx that would run through cmd.exe (.cmd/.bat shims): Python would hand
    our arguments to cmd.exe, which mangles/interprets them."""
    nt = os.name == "nt" if windows is None else windows
    if nt and path.lower().endswith((".cmd", ".bat")):
        raise SbxError(f"{path} is a .cmd/.bat script; cs needs the real sbx.exe (arguments would pass through "
                       "cmd.exe). Put sbx.exe ahead of it on PATH.")
    return path


def require() -> str:
    path = exe.find("sbx")
    if not path:
        raise SbxError("'sbx' (Docker Sandboxes CLI) not found on PATH")
    return check_executable(path)


def run(*args: str, capture: bool = False, check: bool = True, input_: str | None = None) -> subprocess.CompletedProcess:
    sbx_exe = require()
    proc = subprocess.run([sbx_exe, *args], text=True, encoding="utf-8", errors="replace",
                          capture_output=capture, input=input_)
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
    sbx_exe = require()
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        # os.exec* on Windows spawns a child and exits, which breaks the interactive
        # console. Run sbx as a child, ignore Ctrl+C in this parent so it reaches
        # sbx/claude instead of killing the session, and pass the exit code through.
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            rc = subprocess.call([sbx_exe, *args])
        finally:
            signal.signal(signal.SIGINT, old)
        sys.exit(rc)
    os.execv(sbx_exe, [sbx_exe, *args])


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


def kits(name: str) -> list[str]:
    """The kits a sandbox has (paths or refs, as given to `sbx create` / `sbx kit add`)."""
    out = run("inspect", name, "--format", "json", capture=True).stdout
    try:
        data = json.loads(out or "null")
    except ValueError as e:
        raise SbxError(f"unexpected output from sbx inspect {name}: {e}") from e
    found = data.get("kits") if isinstance(data, dict) else None
    if not isinstance(found, list):
        raise SbxError(f"sbx inspect {name} didn't list the sandbox's kits")
    return [k for k in found if isinstance(k, str)]


def _same_path(a: str, b: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(str(b))
    except OSError:
        return False


def _slug_name(path: Path) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", path.name.lower()).strip("-")[:40] or "project"
    return f"claude-{slug}", slug


def name_for(path: Path) -> str:
    """Sandbox name for a project directory: the one cs recorded for it, else one already
    bound to the project or its clean copy, else claude-<dirname> (with a hash suffix if
    that name is taken)."""
    path = path.resolve()
    rec = config.record_for_project(path)
    if rec:
        return rec[0]
    boxes = list_sandboxes()
    copy = config.copy_path(path)
    for s in boxes:
        if any(_same_path(w, path) or _same_path(w, copy) for w in s.workspaces[:1]):
            return s.name
    name, slug = _slug_name(path)
    taken = {s.name for s in boxes} | set(config.load_state()["sandboxes"])
    if name in taken or slug == "project":
        name += "-" + hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:6]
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


def has_deny(host: str, sandbox: str, methods: str = "POST,PUT,PATCH,DELETE") -> bool:
    """Is there a sandbox-scoped deny rule for (at least) these methods on host?"""
    scope = f"sandbox:{sandbox}"
    wanted = set(methods.split(","))
    data = run_json("policy", "ls", sandbox) or {}
    for r in data.get("rules", []) if isinstance(data, dict) else []:
        # method-restricted rules are listed with resource_type "http"
        if (r.get("decision") == "deny" and r.get("scope") == scope and host in (r.get("resources") or [])
                and wanted <= set(r.get("methods") or [])):
            return True
    return False


def deny_methods(host: str, sandbox: str, methods: str = "POST,PUT,PATCH,DELETE") -> bool:
    """Sandbox-scoped deny for the given HTTP methods on host (deny beats allow). Returns
    True if a rule was added, False if it was already there. Raises SbxError unless the rule
    is verifiably in place afterwards."""
    if has_deny(host, sandbox, methods):
        return False
    try:
        run("policy", "deny", "network", "--sandbox", sandbox, "--method", methods, "--", host, capture=True)
    except SbxError as e:
        if "already" not in str(e).lower() and "exists" not in str(e).lower():
            raise
    if not has_deny(host, sandbox, methods):
        raise SbxError(f"the deny rule for {host} is not listed by `sbx policy ls {sandbox}` after adding it")
    return True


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
