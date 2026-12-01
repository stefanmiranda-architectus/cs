"""Per-project secrets and environment for sandboxes.

Two places a value can go:
- brokered: `sbx secret set-custom` stores the real value on the host; the sandbox gets a
  placeholder in the env var, and the sbx proxy swaps it for the real value in request
  HEADERS sent to the listed hosts (not in query strings or bodies).
- env file: plain (non-secret or dev-only) values in ~/.config/claude-sandbox/projects/
  <project>.env, passed to the agent session with `sbx run --env-file` on every launch.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlsplit

from . import config, sbx

_ASSIGN = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_SECRETISH = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|PWD|CREDENTIAL|AUTH|PRIVATE|DSN|SIGNING|SALT)",
                        re.IGNORECASE)
# credentials in a URL: "://" then user, ":" and then (anything, even / or @) up to an "@"
_URL_WITH_PASSWORD = re.compile(r"://[^/\s:@]*:\S*@")
_SENSITIVE_PARAM = re.compile(r"(key|token|secret|password|passwd|sig|signature)", re.IGNORECASE)
_SECRET_PREFIXES = ("sk_live_", "sk_test_", "rk_live_", "ghp_", "gho_", "ghs_", "ghu_", "github_pat_", "glpat-",
                    "xoxb-", "xoxp-", "xoxa-", "xapp-", "AKIA", "ASIA", "AIza", "sk-ant-", "sk-", "-----BEGIN")

Warner = Optional[Callable[[str], None]]


def _closing_quote(text: str, quote: str) -> int:
    """Index of the closing quote in text (after the opening one), or -1."""
    i = 0
    while i < len(text):
        if quote == '"' and text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return -1


def parse_dotenv(text: str, on_warning: Warner = None) -> list[tuple[str, str]]:
    """Parse dotenv text. Splits on "\\n" only. Multi-line values and PEM blocks are skipped
    (with a warning naming only the key); values are never reported."""
    def warn(msg: str) -> None:
        if on_warning:
            on_warning(msg)

    out: list[tuple[str, str]] = []
    lines = [l[:-1] if l.endswith("\r") else l for l in text.split("\n")]
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _ASSIGN.match(raw)
        if "-----BEGIN" in raw and "-----END" not in raw:
            while i < len(lines) and "-----END" not in lines[i]:
                i += 1
            i += 1
            if m:
                warn(f"{m.group(1)}: multi-line value skipped")
            continue
        if not m:
            continue
        key, rest = m.group(1), m.group(2)
        body = rest.lstrip()
        if body[:1] in ('"', "'"):
            quote = body[0]
            end = _closing_quote(body[1:], quote)
            if end < 0:  # multi-line: consume up to the closing quote, skip the variable
                while i < len(lines):
                    j = _closing_quote(lines[i], quote)
                    i += 1
                    if j >= 0:
                        break
                warn(f"{key}: multi-line value skipped")
                continue
            value = body[1:1 + end]
            if quote == '"':
                value = value.replace('\\"', '"').replace("\\\\", "\\")
            out.append((key, value))
            continue
        if rest != body and body.startswith("#"):
            value = ""  # `KEY= # comment`
        else:
            value = re.split(r"\s#", body, maxsplit=1)[0].rstrip()
        out.append((key, value))
    return out


def _entropy(value: str) -> float:
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum(c / len(value) * math.log2(c / len(value)) for c in counts.values())


def classify(key: str, value: str) -> str:
    """'empty' | 'connection' (credentials in a URL; not brokerable) | 'secret' | 'plain'."""
    if not value:
        return "empty"
    if _URL_WITH_PASSWORD.search(value):
        return "connection"
    if "://" in value:
        try:
            if any(_SENSITIVE_PARAM.search(k) for k, _ in parse_qsl(urlsplit(value).query, keep_blank_values=True)):
                return "connection"
        except ValueError:
            pass
    if _SECRETISH.search(key):
        return "secret"
    if value.startswith(_SECRET_PREFIXES) or "hooks.slack.com" in value:
        return "secret"
    # High entropy. For URLs, judge each path/query segment so a plain URL isn't flagged
    # just for being long, but a token embedded in it (webhook paths etc.) is.
    parts = re.split(r"[/?&=#:@]+", value.split("://", 1)[1]) if "://" in value else [value]
    if any(len(p) >= 20 and _entropy(p) >= 3.5 for p in parts):
        return "secret"
    return "plain"


_RESERVED_EXACT = {"GH_TOKEN", "GITHUB_TOKEN", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
                   "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PATH", "HOME", "USER", "SHELL",
                   "PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV", "ENV", "DOCKER_HOST",
                   "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY"}
_RESERVED_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "LD_", "DYLD_", "GIT_", "SBX_")


def is_reserved(key: str) -> bool:
    """Names that would break the sandbox, the proxy or git, or hijack the agent's credentials."""
    k = key.upper()
    return k in _RESERVED_EXACT or k.startswith(_RESERVED_PREFIXES)


# ---- env storage (plain / dev values) ---------------------------------------------
# projects/<key>.env.json is the source of truth (lossless); projects/<key>.env is generated
# from it in docker env-file format (literal KEY=VALUE lines) for `sbx run --env-file`.

def env_json(project: Path) -> Path:
    return config.project_file(project).with_suffix(".env.json")


def env_file(project: Path) -> Path:
    return config.project_file(project).with_suffix(".env")


def read_env(project: Path) -> dict[str, str]:
    f = env_json(project)
    if f.exists():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except ValueError as e:
            msg = (f"{f} is corrupt ({e}). cs will not overwrite it: fix the file, or remove it "
                   f"(the previous version may be in {f.name}.bak).")
            raise config.ConfigError(msg) from e
        return {str(k): str(v) for k, v in data.items()}
    legacy = env_file(project)  # written by older versions of cs
    return dict(parse_dotenv(legacy.read_text(encoding="utf-8"))) if legacy.exists() else {}


def _write_private(path: Path, text: str, backup: bool = False) -> None:
    config.atomic_write(path, text, private=True, backup=backup)


def env_file_text(project: Path, values: dict[str, str]) -> str:
    lines = [f"# project: {config.comment_safe(project.resolve())}"]
    for k, v in values.items():
        if is_reserved(k):
            continue
        if "\n" in v or "\r" in v:
            raise ValueError(f"{k}: values with newlines are not supported")
        lines.append(f"{k}={v}")
    return "\n".join(lines) + "\n"


def write_env(project: Path, values: dict[str, str]) -> None:
    config.ensure()
    text = env_file_text(project, values)  # validates before anything is written
    _write_private(env_json(project), json.dumps(values, indent=2, sort_keys=True) + "\n", backup=True)
    _write_private(env_file(project), text)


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
    sbx.run(*args, input_=value, capture=True)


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
