"""User configuration under ~/.config/claude-sandbox (never mounted into a sandbox)."""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import re
import shutil
import sys
import tempfile
import time
import tomllib
from pathlib import Path


def _config_home() -> Path:
    # Only trust XDG_CONFIG_HOME / APPDATA if absolute; an empty or relative value would
    # put the config (and so the allowlists) under the current project directory.
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg and os.path.isabs(xdg):
        return Path(xdg)
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        if appdata and os.path.isabs(appdata):
            return Path(appdata)
    return Path.home() / ".config"


def _cache_home() -> Path:
    # Same rule as the config home: only absolute overrides are trusted.
    for var in ("CS_CACHE_DIR", "XDG_CACHE_HOME") + (("LOCALAPPDATA",) if os.name == "nt" else ()):
        value = os.environ.get(var, "")
        if value and os.path.isabs(value):
            return Path(value)
    return Path.home() / ".cache"


def cache_dir() -> Path:
    """Where cs keeps clean per-project copies. Never inside a project or the config dir."""
    return _cache_home() / "claude-sandbox"


def _config_dir() -> Path:
    # CS_CONFIG_DIR (absolute only) overrides the location, e.g. for testing.
    override = os.environ.get("CS_CONFIG_DIR", "")
    if override and os.path.isabs(override):
        return Path(override)
    return _config_home() / "claude-sandbox"


CONFIG_DIR = _config_dir()
CONFIG_FILE = CONFIG_DIR / "config.toml"
BASELINE_FILE = CONFIG_DIR / "baseline-domains.txt"
PROJECTS_DIR = CONFIG_DIR / "projects"
STATE_FILE = CONFIG_DIR / "state.json"

KIT_DIR = Path(__file__).parent / "kit" / "dev-tools"

_DEFAULT_CONFIG = """\
# cs configuration

# Where `cs new <name>` creates projects.
workspace = "~/workspace"

# Scan the repo's git history for secrets before creating a sandbox (needs gitleaks or docker).
scan_on_create = true

# Coding agent for new sandboxes: "claude" or "copilot" (override with `cs open --agent`).
agent = "claude"

# Claude Code's permission mode in the sandbox (override per launch with `cs open --permission-mode`):
# "auto" (a classifier approves safe actions and asks about risky ones), "acceptEdits" (file edits
# auto-approved, commands ask), "default"/"manual" (everything asks), "plan", "dontAsk", or
# "bypassPermissions" (nothing asks; the sandbox is the boundary).
claude_permission_mode = "auto"
"""

_DEFAULT_BASELINE = """\
# Domains allowed for every sandbox (applied as global sbx rules).
# One host per line; wildcards like *.example.com and ports like host:443 work.
# The dev-tools kit already allows PyPI, npm, GitHub, Anthropic and AWS/Azure auth.
"""


def no_hooks_dir() -> Path:
    """A path that never exists; git's core.hooksPath is pointed here so no hook can run."""
    return CONFIG_DIR / "no-hooks"


class ConfigError(RuntimeError):
    pass


AGENTS = ("claude", "copilot")


# ---- atomic writes and locks ---------------------------------------------------------

def atomic_write(path: Path, text: str, private: bool = False, backup: bool = False) -> None:
    """Write text to path via a temp file in the same directory and os.replace, so a crash
    never leaves a half-written file. With backup, the previous version is kept as <name>.bak."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if private:
            try:
                os.chmod(tmp, 0o600)  # no-op on Windows: there, privacy relies on the profile's ACLs
            except OSError:
                pass
        if backup and path.exists():
            bak = path.with_name(path.name + ".bak")
            try:
                shutil.copyfile(path, bak)
                if private:
                    os.chmod(bak, 0o600)
            except OSError:
                pass
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


_held_locks: dict[str, int] = {}


@contextlib.contextmanager
def file_lock(lockfile: Path, timeout: float = 30.0, stale: float = 900.0):
    """Cross-platform lock: exclusive creation of `lockfile`. Re-entrant within a process.
    A lock file older than `stale` seconds is assumed to be left over by a crash."""
    key = os.path.normcase(str(lockfile))
    if _held_locks.get(key):
        _held_locks[key] += 1
        try:
            yield
        finally:
            _held_locks[key] -= 1
        return
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lockfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(f"{os.getpid()}\n")
            break
        except FileExistsError:
            try:
                if time.time() - lockfile.stat().st_mtime > stale:
                    lockfile.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise ConfigError(f"another cs run holds the lock {lockfile} (waited {timeout:.0f}s). "
                                  "If no other cs is running, delete that file.")
            time.sleep(0.05)
    _held_locks[key] = 1
    try:
        yield
    finally:
        _held_locks.pop(key, None)
        with contextlib.suppress(OSError):
            lockfile.unlink()


def state_lock():
    return file_lock(STATE_FILE.with_name(STATE_FILE.name + ".lock"), timeout=30.0, stale=120.0)


def ensure() -> None:
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(_DEFAULT_CONFIG, encoding="utf-8")
    if not BASELINE_FILE.exists():
        BASELINE_FILE.write_text(_DEFAULT_BASELINE, encoding="utf-8")


def _load() -> dict:
    ensure()
    try:
        return tomllib.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{CONFIG_FILE}: {e}") from e


def setting(key: str, default: bool) -> bool:
    value = _load().get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{CONFIG_FILE}: '{key}' must be true or false")
    return value


def agent(override: str | None = None) -> str:
    """The configured agent ('claude' | 'copilot'), or the validated override."""
    value = override if override is not None else _load().get("agent", "claude")
    if value not in AGENTS:
        where = "--agent" if override is not None else f"{CONFIG_FILE}: 'agent'"
        raise ConfigError(f"{where} must be one of: {', '.join(AGENTS)} (got {value!r})")
    return value


CLAUDE_MODES = ("acceptEdits", "default", "manual", "plan", "auto", "dontAsk", "bypassPermissions")


def claude_permission_mode(override: str | None = None) -> str:
    """Claude Code's permission mode for sandbox sessions (default: auto)."""
    value = override if override is not None else _load().get("claude_permission_mode", "auto")
    if value not in CLAUDE_MODES:
        where = "--permission-mode" if override is not None else f"{CONFIG_FILE}: 'claude_permission_mode'"
        raise ConfigError(f"{where} must be one of: {', '.join(CLAUDE_MODES)} (got {value!r})")
    return value


def workspace_root() -> Path:
    data = _load()
    ws = data.get("workspace", "~/workspace")
    if not isinstance(ws, str):
        raise ConfigError(f"{CONFIG_FILE}: 'workspace' must be a string")
    return Path(os.path.expanduser(ws))


# ---- per-project domain files ---------------------------------------------------

def _path_key(project: Path) -> str:
    project = project.resolve()
    slug = re.sub(r"[^a-z0-9.-]+", "-", project.name.lower()).strip("-.")[:40] or "project"
    digest = hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}"


def project_file(project: Path) -> Path:
    """Domain file for a project, keyed by its resolved path (not the sandbox name,
    which can be reused by an unrelated project with the same folder name)."""
    return PROJECTS_DIR / f"{_path_key(project)}.txt"


def copy_path(project: Path) -> Path:
    """Where the clean copy of a project (the sandbox's clone source) lives."""
    return cache_dir() / "repos" / _path_key(project)


def read_domains(path: Path) -> list[str]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            line = validate_host(line, allow_private=True)  # gated when added, not when read
        except ConfigError as e:
            print(f"warning: ignoring {line!r} in {path.name}: {e}", file=sys.stderr)
            continue
        if line not in out:
            out.append(line)
    return out


def add_domain(path: Path, host: str, project: Path | None = None) -> bool:
    """Append host to a domain file. Returns False if already present."""
    ensure()
    if host in read_domains(path):
        return False
    text = path.read_text(encoding="utf-8") if path.exists() else (f"# project: {comment_safe(project.resolve())}\n" if project else "")
    if text and not text.endswith("\n"):
        text += "\n"
    atomic_write(path, text + host + "\n")
    return True


def comment_safe(value: object) -> str:
    """A value for a '# ...' comment line: newlines escaped so it can't start a new line."""
    return str(value).replace("\r", "\\r").replace("\n", "\\n")


def remove_domain(path: Path, host: str) -> bool:
    """Remove host from a domain file, keeping comments. Returns False if absent."""
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [l for l in lines if l.split("#", 1)[0].strip() != host]
    if len(kept) == len(lines):
        return False
    atomic_write(path, "".join(kept))
    return True


# ---- host validation ----------------------------------------------------------

_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
_HOST_RE = re.compile(rf"^(?P<wild>\*\*?\.)?(?P<base>{_LABEL}(\.{_LABEL})+)(:(?P<port>\d{{1,5}}))?$")

# Public suffixes and shared-hosting suffixes: a wildcard over one of these would allow
# thousands of unrelated tenants.
_BROAD_SUFFIXES = frozenset("""
co.uk ac.uk org.uk gov.uk me.uk net.uk com.au net.au org.au gov.au edu.au co.nz com.br co.jp
amazonaws.com cloudfront.net azurewebsites.net azureedge.net blob.core.windows.net herokuapp.com
vercel.app netlify.app github.io githubusercontent.com pages.dev workers.dev appspot.com
firebaseapp.com web.app ngrok.io ngrok-free.app onrender.com fly.dev railway.app
""".split())

MIN_V4_PREFIX = 16
MIN_V6_PREFIX = 48


def _check_port(port: str | None, host: str) -> None:
    if port is not None and not 1 <= int(port) <= 65535:
        raise ConfigError(f"invalid port in {host!r}; ports are 1-65535")


_PRIVATE_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.168.0.0/16", "::/128", "::1/128", "fc00::/7", "fe80::/10", "::ffff:0:0/96")]


def _is_private_net(net) -> bool:
    return any(net.version == p.version and net.overlaps(p) for p in _PRIVATE_NETS)


_HOSTNAME_RE = re.compile(rf"^{_LABEL}(\.{_LABEL})+$")


def validate_hostname(host: str) -> str:
    """An exact DNS hostname: no wildcard, port, IP address or CIDR (used for brokered secrets)."""
    h = host.strip().lower().rstrip(".")
    if not _HOSTNAME_RE.match(h) or not re.search(r"[a-z]", h.rsplit(".", 1)[1]):
        raise ConfigError(f"{host!r} is not an exact DNS hostname (no IPs, CIDR ranges, wildcards or ports)")
    if h.endswith((".localhost", ".local", ".internal", ".localdomain")):
        raise ConfigError(f"{host!r} is a local name; brokered values may only go to public hostnames")
    return h


def validate_host(host: str, allow_private: bool = False) -> str:
    """Normalise and validate a host pattern. Raises ConfigError if unsafe/invalid.
    Loopback, link-local, private (RFC1918 etc.) and unspecified addresses are refused
    unless allow_private."""
    h = host.strip().lower().rstrip(".")
    if not h or any(c in h for c in ", \t\r\n") or h.startswith("-"):
        raise ConfigError(f"invalid host {host!r}: one host per call, no spaces or commas")
    if h in {"*", "**"} or h.startswith("**:") or h.startswith("*:"):
        raise ConfigError("refusing to allow every host; use `sbx policy allow network` directly if you really mean it")
    base, port = (h.rsplit(":", 1) if h.count(":") == 1 else (h, None))
    try:
        net = ipaddress.ip_network(base, strict=False)
    except ValueError:
        net = None
    if net is not None:
        if port is not None:
            if not port.isdigit():
                raise ConfigError(f"invalid port in {host!r}")
            _check_port(port, host)
        if net.network_address.is_unspecified or net.prefixlen < (MIN_V4_PREFIX if net.version == 4 else MIN_V6_PREFIX):
            raise ConfigError(f"network {host!r} is too broad (minimum /{MIN_V4_PREFIX} for IPv4, "
                              f"/{MIN_V6_PREFIX} for IPv6)")
        if not allow_private and (_is_private_net(net) or net.network_address.is_multicast):
            raise ConfigError(f"{host!r} is a loopback, link-local, private or reserved address range; these "
                              "reach the host or your LAN. Pass --private if you really mean it.")
        return h
    m = _HOST_RE.match(h)
    if not m:
        raise ConfigError(f"invalid host {host!r}; expected e.g. api.example.com, *.example.com or host:443")
    _check_port(m.group("port"), host)
    if not allow_private and m.group("base").endswith((".localhost", ".local", ".internal", ".localdomain")):
        raise ConfigError(f"{host!r} is a local name; pass --private if you really mean it")
    if m.group("wild"):
        wbase = m.group("base")
        labels = wbase.split(".")
        if (len(labels) < 2 or wbase in _BROAD_SUFFIXES
                or (len(labels) == 2 and all(len(x) <= 3 for x in labels))):
            raise ConfigError(f"wildcard {host!r} is too broad (covers a public or shared-hosting suffix)")
    return h


# ---- state: applied rules + sandbox records ----------------------------------------
# {"rules": {scope: [hosts cs added]},
#  "sandboxes": {name: {"project": path, "mode": "clone"|"mount", "copy": path}}}

def _empty_state() -> dict:
    return {"rules": {}, "sandboxes": {}}


MODES = ("clone", "mount")
_warned: set[str] = set()


def _warn_once(msg: str) -> None:
    if msg not in _warned:
        _warned.add(msg)
        print(f"warning: {msg}", file=sys.stderr)


def repos_dir() -> Path:
    return cache_dir() / "repos"


def _inside_repos(copy: str) -> bool:
    try:
        c, r = Path(os.path.realpath(copy)), Path(os.path.realpath(repos_dir()))
    except OSError:
        return False
    return c != r and r in c.parents


def _valid_record(name: str, rec: dict) -> dict | None:
    """Normalised sandbox record, or None (treated as a legacy sandbox, with a warning)."""
    project = rec.get("project")
    if not isinstance(project, str) or not project:
        _warn_once(f"state.json: record for {name} has no valid 'project'; treating it as a legacy sandbox")
        return None
    mode = rec.get("mode")
    if mode not in MODES:
        _warn_once(f"state.json: record for {name} has an invalid mode {mode!r}; treating it as a legacy sandbox")
        return None
    copy = rec.get("copy", "")
    if mode == "clone" and (not isinstance(copy, str) or not copy or not _inside_repos(copy)):
        _warn_once(f"state.json: record for {name} has a 'copy' outside {repos_dir()}; treating it as a "
                   "legacy sandbox (cs will not delete or fetch from it)")
        return None
    if mode == "mount":
        copy = copy if isinstance(copy, str) else ""
    agent_ = rec.get("agent", "claude")  # records from before agent selection are Claude sandboxes
    if agent_ not in AGENTS:
        _warn_once(f"state.json: record for {name} has an unknown agent {agent_!r}; assuming claude")
        agent_ = "claude"
    return {"project": project, "mode": mode, "copy": copy, "agent": agent_}


def load_state() -> dict:
    """The state, normalised. A file that exists but can't be parsed raises ConfigError
    (cs never overwrites it): fix or remove it."""
    try:
        text = STATE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_state()
    except OSError as e:
        raise ConfigError(f"cannot read {STATE_FILE}: {e}") from e
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        msg = (f"{STATE_FILE} is corrupt ({e}). cs will not overwrite it: fix the file, or remove it "
               f"(a copy of the previous version may be in {STATE_FILE.name}.bak).")
        raise ConfigError(msg) from e
    if "rules" not in data and "sandboxes" not in data:
        data = {"rules": data}  # old flat format: scope -> hosts
    rules = data.get("rules")
    boxes = data.get("sandboxes")
    sandboxes = {}
    for k, v in (boxes if isinstance(boxes, dict) else {}).items():
        rec = _valid_record(k, v) if isinstance(v, dict) else None
        if rec:
            sandboxes[k] = rec
    return {
        "rules": {k: [str(x) for x in v] for k, v in (rules if isinstance(rules, dict) else {}).items()
                  if isinstance(v, list)},
        "sandboxes": sandboxes,
    }


def save_state(state: dict) -> None:
    ensure()
    with state_lock():
        atomic_write(STATE_FILE, json.dumps(state, indent=2, sort_keys=True) + "\n", backup=True)


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def sandbox_record(name: str) -> dict | None:
    return load_state()["sandboxes"].get(name)


def record_for_project(project: Path) -> tuple[str, dict] | None:
    for name, rec in load_state()["sandboxes"].items():
        if _norm(rec["project"]) == _norm(project):
            return name, rec
    return None


def record_sandbox(name: str, project: Path, mode: str, copy: Path | None, agent_: str = "claude") -> None:
    ensure()
    with state_lock():  # read-modify-write
        state = load_state()
        state["sandboxes"][name] = {"project": str(project.resolve()), "mode": mode,
                                    "copy": str(copy) if copy else "", "agent": agent_}
        save_state(state)


def set_rules(scope: str, hosts: list[str]) -> None:
    ensure()
    with state_lock():
        state = load_state()
        state["rules"][scope] = list(hosts)
        save_state(state)


def forget_sandbox(name: str) -> None:
    ensure()
    with state_lock():
        state = load_state()
        state["sandboxes"].pop(name, None)
        state["rules"].pop(f"sandbox:{name}", None)
        save_state(state)
