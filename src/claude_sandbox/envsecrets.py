"""Per-project secrets and environment for sandboxes.

Two places a value can go:
- brokered: `sbx secret set-custom` stores the real value on the host; the sandbox gets a
  placeholder in the env var, and the sbx proxy swaps it for the real value in request
  HEADERS sent to the listed hosts (not in query strings or bodies).
- env file: plain (non-secret or dev-only) values in ~/.config/claude-sandbox/projects/
  <project>.env, passed to the agent session with `sbx run --env-file` on every launch.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import config, sbx

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_SECRETISH = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|PWD|CREDENTIAL|AUTH|PRIVATE|DSN|SIGNING|SALT)",
                        re.IGNORECASE)
_URL_WITH_PASSWORD = re.compile(r"^[a-z][a-z0-9+.-]*://[^/\s:@]*:[^/\s@]+@", re.IGNORECASE)


def parse_dotenv(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = _LINE.match(raw)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        out.append((key, value))
    return out


def classify(key: str, value: str) -> str:
    """'empty' | 'connection' (credentials in a URL; not brokerable) | 'secret' | 'plain'."""
    if not value:
        return "empty"
    if _URL_WITH_PASSWORD.match(value):
        return "connection"
    if _SECRETISH.search(key):
        return "secret"
    return "plain"


# ---- env file (plain / dev values) ------------------------------------------------

def env_file(project: Path) -> Path:
    return config.project_file(project).with_suffix(".env")


def read_env(project: Path) -> dict[str, str]:
    f = env_file(project)
    return dict(parse_dotenv(f.read_text())) if f.exists() else {}


def write_env(project: Path, values: dict[str, str]) -> None:
    config.ensure()
    f = env_file(project)
    lines = [f"# project: {project.resolve()}"]
    for k, v in values.items():
        if "\n" in v:
            raise ValueError(f"{k}: multi-line values are not supported")
        lines.append(f"{k}={v}")
    f.touch(mode=0o600, exist_ok=True)
    os.chmod(f, 0o600)
    f.write_text("\n".join(lines) + "\n")


# ---- brokered secrets ---------------------------------------------------------------

@dataclass
class Brokered:
    env: str
    hosts: list[str]
    placeholder: str


def brokered(sandbox: str) -> list[Brokered]:
    data = sbx.run_json("secret", "ls", "--sandbox", sandbox) or {}
    out = []
    for s in data.get("custom_secrets") or []:
        if isinstance(s, dict) and s.get("scope") == sandbox and s.get("env") and s.get("placeholder"):
            out.append(Brokered(str(s["env"]), [str(h) for h in s.get("targets") or []], str(s["placeholder"])))
    return out


def broker(sandbox: str, env: str, value: str, hosts: list[str]) -> None:
    for b in brokered(sandbox):
        if b.env == env:
            unbroker(sandbox, b)
    args = ["secret", "set-custom", "--sandbox", sandbox, "--env", env, "--value-stdin"]
    for h in hosts:
        args += ["--host", h]
    sbx.require()
    proc = subprocess.run(["sbx", *args], input=value, text=True, capture_output=True)
    if proc.returncode != 0:
        raise sbx.SbxError(f"sbx secret set-custom failed: {(proc.stderr or proc.stdout).strip()}")


def unbroker(sandbox: str, b: Brokered) -> None:
    sbx.run("secret", "rm", "--sandbox", sandbox, "--placeholder", b.placeholder, "-f", capture=True)


def run_args(sandbox: str, project: Path) -> list[str]:
    """Extra `sbx run` flags: the project's env file and brokered placeholders."""
    args: list[str] = []
    f = env_file(project)
    if f.exists():
        args += ["--env-file", str(f)]
    try:
        for b in brokered(sandbox):
            args += ["--env", f"{b.env}={b.placeholder}"]
    except sbx.SbxError:
        pass
    return args
