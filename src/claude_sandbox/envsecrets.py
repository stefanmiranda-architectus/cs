"""Per-project secrets and environment for sandboxes.

Two places a value can go:
- brokered: `sbx secret set-custom` stores the real value on the host; the sandbox gets a
  placeholder in the env var, and the sbx proxy swaps it for the real value in request
  HEADERS sent to the listed hosts (not in query strings or bodies).
- env file: plain (non-secret or dev-only) values in ~/.config/claude-sandbox/projects/
  <project>.env, passed to the agent session with `sbx run --env-file` on every launch.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import math
import secrets as _random
import os
import re
import subprocess
import sys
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


def parse_dotenv(text: str, on_warning: Warner = None, skipped: Optional[set[str]] = None) -> list[tuple[str, str]]:
    """Parse dotenv text. Splits on "\\n" only. Multi-line values and PEM blocks are skipped
    (with a warning naming only the key, and the key added to `skipped`); values are never reported."""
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
                if skipped is not None:
                    skipped.add(m.group(1))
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
                if skipped is not None:
                    skipped.add(key)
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
    """'empty' | 'connection' (credentials in a URL; not brokerable) | 'signing' (signs requests, never
    travels; not brokerable) | 'secret' | 'plain'."""
    if not value:
        return "empty"
    if key.upper().endswith("SECRET_ACCESS_KEY"):
        return "signing"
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


# ---- what earlier imports decided ---------------------------------------------------
# projects/<key>.imports.json: per variable, a keyed fingerprint (HMAC-SHA256) of the value it had in
# the .env file, what was chosen (b/d/p/s) and which file it came from. Lets a re-import skip what
# hasn't changed without storing brokered values. The key sits next to it in the config dir, so this
# only protects against the imports file leaking on its own (env.json there holds plain values anyway).

def imports_file(project: Path) -> Path:
    return config.project_file(project).with_suffix(".imports.json")


_HEX64 = re.compile(r"[0-9a-f]{64}")


def _fingerprint_key() -> bytes:
    return _load_key(config.CONFIG_DIR / "fingerprint.key")


@functools.cache
def _load_key(f: Path) -> bytes:
    """Created once (exclusively, so two first runs can't end up with different keys), then read.
    Raises config.ConfigError if it can't be read or created, or is malformed."""
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    except OSError as e:
        raise config.ConfigError(f"can't create {f}: {e}") from e
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_random.token_hex(32) + "\n")
    try:
        text = f.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise config.ConfigError(f"can't read {f}: {e}") from e
    if not _HEX64.fullmatch(text):
        raise config.ConfigError(f"{f} is malformed; delete it (the next `cs secrets import` then asks "
                                 "about every variable again)")
    return bytes.fromhex(text)


def hosts_id(hosts: list[str]) -> str:
    return ",".join(sorted(h.lower() for h in hosts))


def fingerprint(key: str, value: str) -> str:
    return hmac.new(_fingerprint_key(), f"{key}\0{value}".encode("utf-8"), hashlib.sha256).hexdigest()


def read_imports(project: Path) -> dict[str, dict[str, str]]:
    try:
        data = json.loads(imports_file(project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # missing or unreadable: everything is simply asked again
    if not isinstance(data, dict):
        return {}
    return {str(k): {str(a): str(b) for a, b in v.items()} for k, v in data.items() if isinstance(v, dict)}


def write_imports(project: Path, data: dict[str, dict[str, str]]) -> None:
    _write_private(imports_file(project), json.dumps(data, indent=2, sort_keys=True) + "\n")


# ---- brokered secrets ---------------------------------------------------------------

@dataclass
class Brokered:
    env: str
    hosts: list[str]
    placeholder: str
    kind: Optional[str] = None  # "command" for secrets sbx gets by running a command (cs tokens)
    source: Optional[str] = None
    refresh: Optional[str] = None


def brokered(sandbox: str) -> list[Brokered]:
    data = sbx.run_json("secret", "ls", "--sandbox", sandbox) or {}
    out = []
    for s in data.get("custom_secrets") or []:
        if isinstance(s, dict) and s.get("scope") == sandbox and s.get("env") and s.get("placeholder"):
            out.append(Brokered(str(s["env"]), [str(h) for h in s.get("targets") or []], str(s["placeholder"]),
                                str(s["kind"]) if s.get("kind") else None,
                                str(s["source"]) if s.get("source") else None,
                                str(s["refresh"]) if s.get("refresh") else None))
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


# ---- tokens: the host exchanges an OAuth client secret for a short-lived access token ----
# The proxy only swaps placeholders in headers, and client secrets travel in the POST body of the
# token request. So the client secret stays in tokens/<sandbox>-<VAR>.json on the host, sbx runs
# `python -m claude_sandbox.tokenhelper <file>` to get a token (re-run after the refresh time) and
# brokers that as a normal secret for the API's hosts.

COMMON_SCOPES = [
    ("Power BI", "https://analysis.windows.net/powerbi/api/.default", ["api.powerbi.com"]),
    ("Microsoft Graph", "https://graph.microsoft.com/.default", ["graph.microsoft.com"]),
    ("Azure Resource Manager", "https://management.azure.com/.default", ["management.azure.com"]),
    ("Azure Storage", "https://storage.azure.com/.default", []),
]
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_TENANT_DOMAIN = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.onmicrosoft\.com", re.IGNORECASE)
_REFRESH = re.compile(r"([1-9][0-9]*)([mh])")


def lookup(values: dict[str, str], name: str) -> Optional[str]:
    """A variable's value by name, ignoring case; None if missing or empty."""
    up = name.upper()
    return next((v for k, v in values.items() if k.upper() == up and v), None)


def default_mode(key: str, file_vars: Optional[dict[str, str]] = None) -> tuple[str, str]:
    """(default choice 's' or 't', why) for brokering this variable. Token only for an OAuth client secret
    whose client ID sits next to it in the file."""
    if "CLIENT_SECRET" in key.upper() and (file_vars is None or lookup(file_vars, client_id_name(key))):
        return "t", "OAuth client secrets are sent in the request body, which the proxy can't fill in"
    return "s", "works if your app sends it unchanged in a header such as Authorization or X-Api-Key"


def entra_url(tenant: str) -> str:
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"


def parse_token_endpoint(text: str) -> str:
    """A full https token URL, or an Azure tenant (GUID or *.onmicrosoft.com) turned into the Entra v2 URL."""
    text = text.strip()
    if _GUID.fullmatch(text) or _TENANT_DOMAIN.fullmatch(text):
        return entra_url(text)
    parts = urlsplit(text)
    if parts.scheme != "https":
        raise config.ConfigError("give an Azure tenant ID (GUID or *.onmicrosoft.com) or the full https:// token URL")
    if parts.username or parts.password or not parts.hostname:
        raise config.ConfigError("the token URL must be a plain https URL without credentials")
    config.validate_hostname(parts.hostname)
    return text


def token_sibling_names(key: str) -> tuple[list[str], str]:
    """(tenant variable names to look for, default token variable name) for an OAuth client secret."""
    i = key.upper().find("CLIENT_SECRET")
    if i >= 0:
        prefix = key[:i]
    else:
        prefix = key.rsplit("_", 1)[0] + "_" if "_" in key else ""
    return [prefix + "TENANT_ID", "AZURE_TENANT_ID"], prefix + "ACCESS_TOKEN"


def client_id_name(key: str) -> str:
    i = key.upper().find("CLIENT_SECRET")
    if i >= 0:
        return key[:i] + "CLIENT_ID"
    i = key.upper().rfind("SECRET")
    return key[:i] + "ID" + key[i + 6:] if i >= 0 else ""


def parse_refresh(text: str) -> str:
    m = _REFRESH.fullmatch(text.strip().lower())
    if not m:
        raise config.ConfigError("use a duration like 45m or 2h")
    return m.group(0)


_DURATION = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


def duration_seconds(text: Optional[str]) -> Optional[int]:
    """Seconds in a duration like 45m, 1h or 1h0m0s; None if it isn't one."""
    m = _DURATION.fullmatch((text or "").strip().lower())
    if not text or not m or not any(m.groups()):
        return None
    h, mi, sec = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + sec


def valid_env_name(name: str) -> bool:
    return bool(_ENV_NAME.fullmatch(name))


def token_config_name(sandbox: str, var: str) -> str:
    return f"{sandbox}-{var}.json"


def tokens_dir() -> Path:
    d = config.CONFIG_DIR / "tokens"
    d.mkdir(parents=True, exist_ok=True)
    try:
        d.chmod(0o700)
    except OSError:
        pass  # Windows
    return d


def token_config_path(sandbox: str, var: str) -> Path:
    return config.CONFIG_DIR / "tokens" / token_config_name(sandbox, var)


def write_token_config(path: Path, cfg: dict[str, str]) -> None:
    tokens_dir()
    config.atomic_write(path, json.dumps(cfg, indent=2, sort_keys=True) + "\n", private=True)


def read_token_config(path: Path) -> Optional[dict[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else None


def forget_tokens(sandbox: str, project: Optional[Path]) -> None:
    """The sandbox is gone (sbx drops its secrets): delete its token files and the project's token records."""
    d = config.CONFIG_DIR / "tokens"
    if d.is_dir():
        for f in d.glob(glob_escape(f"{sandbox}-") + "*.json"):
            f.unlink(missing_ok=True)
    if project is not None and imports_file(project).exists():
        imports = read_imports(project)
        kept = {k: r for k, r in imports.items() if r.get("how") != "t"}
        if kept != imports:
            write_imports(project, kept)


def glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)


def helper_argv(cfg_path: Path) -> list[str]:
    """Isolated mode (-I): no PYTHONPATH or current-directory imports for a process that handles a secret."""
    return [sys.executable, "-I", "-m", "claude_sandbox.tokenhelper", str(cfg_path)]


def check_token(cfg: dict[str, str], refresh: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """Fetch a token once with the helper. Returns (problem, note): problem is None if it worked, else a
    short message (never the secret); note is a warning when the token lives too short for the refresh time."""
    d = tokens_dir()
    for old in d.glob("check-*.json"):  # left behind by an interrupted check
        old.unlink(missing_ok=True)
    tmp = d / f"check-{_random.token_hex(6)}.json"
    write_token_config(tmp, cfg)
    try:
        r = subprocess.run(helper_argv(tmp), capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=60, cwd=config.CONFIG_DIR, env={**os.environ, "CS_TOKEN_INFO": "1"})
    except (OSError, subprocess.SubprocessError) as e:
        return f"could not run the token helper: {e}", None
    finally:
        tmp.unlink(missing_ok=True)
    stderr = (r.stderr or "").strip()
    if r.returncode == 0 and r.stdout.strip():
        m = re.search(r"expires_in=(\d+)", stderr)
        want = duration_seconds(refresh)
        if m and want is not None and int(m.group(1)) < want + 300:
            life = int(m.group(1))
            return None, (f"the token lives {life // 60} min but the refresh time is {refresh}: it could expire "
                          f"before it is renewed. Use a refresh of about {max(1, life // 120)}m.")
        return None, None
    msg = stderr.replace(cfg.get("client_secret", "\0"), "***") or "the token helper failed"
    if "invalid_client" in msg:
        msg += "\n  Hint: use the client secret's Value (shown once when created), not its Secret ID."
    return msg, None


def _set_command_secret(sandbox: str, env: str, hosts: list[str], command: str, refresh: str) -> None:
    args = ["secret", "set-custom", "--sandbox", sandbox, "--env", env, "--command", command, "--refresh", refresh]
    for h in hosts:
        args += ["--host", h]
    sbx.run(*args, capture=True)


def broker_token(sandbox: str, token_var: str, source_var: str, hosts: list[str], command: str,
                 refresh: str) -> bool:
    """Register the helper command with sbx as the secret for token_var; the source variable is not set.
    The helper reads its config file on every refresh, so when sbx already has the same command, hosts and
    refresh for token_var nothing is re-registered (returns False: the placeholder stays the same). sbx
    refuses a second entry for one variable, so changed settings mean remove, then set; if setting fails,
    the old entry is put back before the error is raised. Returns True when (re)registered."""
    entries = brokered(sandbox)
    existing = [b for b in entries if b.env == token_var]
    same = (len(existing) == 1 and existing[0].kind == "command" and existing[0].source == command
            and hosts_id(existing[0].hosts) == hosts_id(hosts)
            and duration_seconds(existing[0].refresh) == duration_seconds(refresh))
    if not same:
        for b in existing:
            unbroker(sandbox, b)
        try:
            _set_command_secret(sandbox, token_var, hosts, command, refresh)
        except sbx.SbxError:
            for b in existing:
                if b.kind == "command" and b.source and b.refresh:
                    try:
                        _set_command_secret(sandbox, b.env, b.hosts, b.source, b.refresh)
                    except sbx.SbxError:
                        pass
            raise
    for b in entries:
        if b.env == source_var:
            unbroker(sandbox, b)
    return not same


AGENT_NOTE = "/etc/cs-agent/env-vars.md"


def agent_note(sandbox: str, project: Path) -> str:
    """What the agent needs to use the project's credentials: variable names, hosts and how to send them.
    Never values or placeholders. Names are validated env names and hosts validated hostnames."""
    try:
        brokered_now = brokered(sandbox)
    except sbx.SbxError:
        brokered_now = []
    sources = {r.get("token_var"): k for k, r in read_imports(project).items() if r.get("how") == "t"}
    lines = ["# Environment variables for this project's APIs (written by cs at session start)", "",
             "Names and hosts only, never values. Brokered variables hold placeholders: the sandbox proxy",
             "swaps in the real value only in HTTP request **headers** (not URLs or bodies), and only on",
             "requests to the listed hosts. Use them as-is; never print them or try to recover the real values.",
             ""]
    if not brokered_now:
        lines.append("No brokered credentials are set up for this project.")
    for b in sorted(brokered_now, key=lambda b: b.env):
        hosts = ", ".join(b.hosts) or "(no hosts)"
        if b.kind == "command":
            src = sources.get(b.env)
            lines.append(f"- `{b.env}`: OAuth access token for {hosts}. Send `Authorization: Bearer ${b.env}`. "
                         "The developer's host refreshes the real token; the placeholder never changes, so "
                         "treat it as never expiring and don't request tokens yourself."
                         + (f" (Made from `{src}`, which is not available to you.)" if src else ""))
        else:
            lines.append(f"- `{b.env}`: secret for {hosts}. Send it unchanged in a request header (for example "
                         "`Authorization: Bearer ...` or `X-Api-Key`), as the API expects.")
    env_names = sorted(k for k in read_env(project) if not is_reserved(k))
    if env_names:
        lines += ["", "Plain environment variables the developer set (real or dev values): "
                  + ", ".join(f"`{k}`" for k in env_names) + "."]
    lines += ["", "If a credential you need isn't listed, ask the developer to run `cs secrets import .env` "
              "on their host (and restart your session with `cs`)."]
    return "\n".join(lines) + "\n"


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
