"""User configuration under ~/.config/claude-sandbox (never mounted into a sandbox)."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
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
"""

_DEFAULT_BASELINE = """\
# Domains allowed for every sandbox (applied as global sbx rules).
# One host per line; wildcards like *.example.com and ports like host:443 work.
# The dev-tools kit already allows PyPI, npm, GitHub, Anthropic and AWS/Azure auth.
"""


class ConfigError(RuntimeError):
    pass


def ensure() -> None:
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(_DEFAULT_CONFIG)
    if not BASELINE_FILE.exists():
        BASELINE_FILE.write_text(_DEFAULT_BASELINE)


def _load() -> dict:
    ensure()
    try:
        return tomllib.loads(CONFIG_FILE.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{CONFIG_FILE}: {e}") from e


def setting(key: str, default: bool) -> bool:
    value = _load().get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{CONFIG_FILE}: '{key}' must be true or false")
    return value


def workspace_root() -> Path:
    data = _load()
    ws = data.get("workspace", "~/workspace")
    if not isinstance(ws, str):
        raise ConfigError(f"{CONFIG_FILE}: 'workspace' must be a string")
    return Path(os.path.expanduser(ws))


# ---- per-project domain files ---------------------------------------------------

def project_file(project: Path) -> Path:
    """Domain file for a project, keyed by its resolved path (not the sandbox name,
    which can be reused by an unrelated project with the same folder name)."""
    project = project.resolve()
    slug = re.sub(r"[^a-z0-9.-]+", "-", project.name.lower()).strip("-.")[:40] or "project"
    digest = hashlib.sha256(str(project).encode()).hexdigest()[:10]
    return PROJECTS_DIR / f"{slug}-{digest}.txt"


def read_domains(path: Path) -> list[str]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line and line not in out:
            out.append(line)
    return out


def add_domain(path: Path, host: str, project: Path | None = None) -> bool:
    """Append host to a domain file. Returns False if already present."""
    ensure()
    if host in read_domains(path):
        return False
    text = path.read_text() if path.exists() else (f"# project: {project.resolve()}\n" if project else "")
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(text + host + "\n")
    return True


def remove_domain(path: Path, host: str) -> bool:
    """Remove host from a domain file, keeping comments. Returns False if absent."""
    if not path.exists():
        return False
    lines = path.read_text().splitlines(keepends=True)
    kept = [l for l in lines if l.split("#", 1)[0].strip() != host]
    if len(kept) == len(lines):
        return False
    path.write_text("".join(kept))
    return True


# ---- host validation ----------------------------------------------------------

_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
_HOST_RE = re.compile(rf"^(\*\*?\.)?{_LABEL}(\.{_LABEL})+(:\d{{1,5}})?$")


def validate_host(host: str) -> str:
    """Normalise and validate a host pattern. Raises ConfigError if unsafe/invalid."""
    h = host.strip().lower().rstrip(".")
    if not h or any(c in h for c in ", \t\r\n") or h.startswith("-"):
        raise ConfigError(f"invalid host {host!r}: one host per call, no spaces or commas")
    if h in {"*", "**"} or h.startswith("**:") or h.startswith("*:"):
        raise ConfigError("refusing to allow every host; use `sbx policy allow network` directly if you really mean it")
    try:
        ipaddress.ip_network(h.split(":")[0] if h.count(":") == 1 else h, strict=False)
        return h
    except ValueError:
        pass
    if not _HOST_RE.match(h):
        raise ConfigError(f"invalid host {host!r}; expected e.g. api.example.com, *.example.com or host:443")
    if h.startswith("*") and h.count(".") < 2:
        raise ConfigError(f"wildcard {host!r} is too broad (covers a whole top-level domain)")
    return h


# ---- applied-rule state (so removals from the files can be revoked) -------------

def load_state() -> dict[str, list[str]]:
    try:
        data = json.loads(STATE_FILE.read_text())
        return {k: list(v) for k, v in data.items() if isinstance(v, list)}
    except (FileNotFoundError, ValueError, AttributeError):
        return {}


def save_state(state: dict[str, list[str]]) -> None:
    ensure()
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
