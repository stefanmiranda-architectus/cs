"""Extra tools for a project's sandbox (`cs tools`), added as sbx "mixin" kits on top of the dev-tools kit.

The agent can't install system tools itself (the runtime allowlist has no Debian/Microsoft download
servers), so the developer adds them here. Each entry in the project's list is one of:
  <stack>      a ready-made kit shipped with cs (kit/stacks/<stack>/spec.yaml), e.g. dotnet
  apt:<pkg>    one Debian package, installed by a kit cs generates
  /abs/path    a team-maintained kit directory
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import config

STACKS_DIR = Path(__file__).parent / "kit" / "stacks"
APT_KITS_DIRNAME = "kits"
APT_PREFIX = "apt:"
_STACK = re.compile(r"[a-z0-9][a-z0-9_-]*")
_APT = re.compile(r"[a-z0-9][a-z0-9+.-]*")
_APT_MAX = 100


class ToolsError(ValueError):
    pass


def tools_file(project: Path) -> Path:
    return config.PROJECTS_DIR / f"{config._path_key(project)}.tools"


def apt_kits_dir() -> Path:
    return config.CONFIG_DIR / APT_KITS_DIRNAME


def _plausible(entry: str) -> bool:
    """Is a line of the list file well-formed (without looking at the disk)?"""
    if entry.startswith(APT_PREFIX):
        return _apt_ok(entry[len(APT_PREFIX):])
    if _STACK.fullmatch(entry):
        return True
    return _is_abs(entry) and not any(ord(c) < 32 for c in entry)


def _is_abs(entry: str) -> bool:
    return Path(entry).is_absolute() or entry.startswith("/")


def _apt_ok(pkg: str) -> bool:
    return len(pkg) <= _APT_MAX and _APT.fullmatch(pkg) is not None and not pkg.endswith(".")


@dataclass
class Listing:
    entries: list[str] = field(default_factory=list)
    pins: dict[str, str] = field(default_factory=dict)  # custom kit path -> SHA-256 recorded when it was added
    skipped: list[str] = field(default_factory=list)  # malformed lines (dropped when the file is rewritten)


def load(project: Path) -> Listing:
    """The project's list. Lines are `<entry>`, or `<abs kit path>\t<sha256>` for custom kits."""
    f = tools_file(project)
    try:
        text = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Listing()
    except (OSError, UnicodeDecodeError) as e:
        raise ToolsError(f"can't read {f}: {e}; fix or delete it") from e
    out = Listing()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entry, _, pin = line.partition("\t")
        entry, pin = entry.strip(), pin.strip()
        if not _plausible(entry) or (pin and not _SHA.fullmatch(pin)):
            out.skipped.append(line)
        elif entry not in out.entries:
            out.entries.append(entry)
            if pin and kind(entry) == "custom":
                out.pins[entry] = pin
    return out


def read(project: Path) -> list[str]:
    return load(project).entries


def write(project: Path, entries: list[str], pins: dict[str, str] | None = None) -> None:
    header = f"# Extra tools of {config.comment_safe(project)} added to its sandbox (cs tools)\n"
    pins = pins or {}
    lines = [f"{e}\t{pins[e]}\n" if e in pins else f"{e}\n" for e in entries]
    config.atomic_write(tools_file(project), header + "".join(lines))


_SHA = re.compile(r"[0-9a-f]{64}")
_HASH_MAX_FILES = 2000
_HASH_MAX_BYTES = 20_000_000


def kit_hash(d: Path) -> str:
    """SHA-256 over a kit directory: sorted relative paths and file contents. Symlinks, and kits
    that are huge, are refused (a kit is a few small files)."""
    h = hashlib.sha256()
    files = 0
    total = 0
    for root, dirs, names in os.walk(d, followlinks=False):
        dirs.sort()
        for n in sorted(names):
            f = Path(root) / n
            if f.is_symlink():
                raise ToolsError(f"{f} is a symbolic link; kits can't contain links")
            files += 1
            total += f.stat().st_size
            if files > _HASH_MAX_FILES or total > _HASH_MAX_BYTES:
                raise ToolsError(f"{d} is too big for a kit (more than {_HASH_MAX_FILES} files or "
                                 f"{_HASH_MAX_BYTES // 1_000_000} MB)")
            rel = f.relative_to(d).as_posix().encode("utf-8")
            h.update(len(rel).to_bytes(4, "big") + rel)
            data = f.read_bytes()
            h.update(len(data).to_bytes(8, "big") + data)
    return h.hexdigest()


def inside(path: Path | str, project: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(project))
        return True
    except ValueError:
        return False


def check_custom(project: Path, entry: str) -> None:
    """Custom kits must live outside the project: the agent's commits could otherwise change them."""
    if inside(entry, project):
        raise ToolsError(f"{entry} is inside the project; keep team kits outside the repo (or in a separate repo), "
                         "so the agent's commits can't change what runs in the sandbox")


def resolve(project: Path, entry: str, pins: dict[str, str]) -> Path:
    """The kit directory to give sbx for an entry, after the checks for custom kits (outside the
    project, unchanged since `cs tools add`). Raises ToolsError."""
    d = kit_dir(entry)
    if kind(entry) == "custom":
        check_custom(project, entry)
        pin = pins.get(entry)
        if pin is None:
            raise ToolsError(f"{entry} has no recorded checksum; review it and run `cs tools add {entry}` again")
        if kit_hash(d) != pin:
            raise ToolsError(f"{entry} changed since you added it; review it and run `cs tools add {entry}` again")
    return d


def find_entry(entries: list[str], arg: str) -> str | None:
    """The stored entry an argument of `cs tools rm` names: exactly, by resolved path (the folder
    may be gone), or by a unique folder name."""
    arg = arg.strip()
    if arg in entries:
        return arg
    customs = [e for e in entries if kind(e) == "custom"]
    if any(c in arg for c in "/\\") or arg.startswith(("~", ".")):
        want = os.path.normcase(str(Path(arg).expanduser().resolve()))
        return next((e for e in customs if os.path.normcase(e) == want), None)
    named = [e for e in customs if _norm(e).rsplit("/", 1)[-1] == arg]
    return named[0] if len(named) == 1 else None


_DISPLAY = re.compile(r"^displayName:\s*(.+?)\s*$", re.MULTILINE)


def stacks() -> dict[str, str]:
    """Ready-made stacks: name -> displayName (from each stack's spec.yaml)."""
    out: dict[str, str] = {}
    try:
        dirs = sorted(p for p in STACKS_DIR.iterdir() if (p / "spec.yaml").is_file())
    except OSError:
        return out
    for d in dirs:
        if not _STACK.fullmatch(d.name):
            continue
        try:
            m = _DISPLAY.search((d / "spec.yaml").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            m = None
        name = m.group(1).strip().strip("\"'") if m else d.name
        out[d.name] = name
    return out


def parse(arg: str) -> str:
    """Check a `cs tools add` argument and return the entry to store. Raises ToolsError."""
    arg = arg.strip()
    if arg.startswith(APT_PREFIX):
        pkg = arg[len(APT_PREFIX):]
        if not _apt_ok(pkg):
            raise ToolsError(f"'{pkg}' is not a valid Debian package name (lowercase letters, digits, '+', '.', "
                             f"'-'; starting with a letter or digit; at most {_APT_MAX} characters)")
        return arg
    if not arg:
        raise ToolsError("empty tool name")
    if any(c in arg for c in "/\\") or arg.startswith(("~", ".")):
        p = Path(arg).expanduser().resolve()
        if not p.is_dir():
            raise ToolsError(f"{p} is not a directory")
        entry = str(p)
        if any(ord(c) < 32 for c in entry):
            raise ToolsError("kit paths can't contain control characters")
        return entry
    if arg in stacks():
        return arg
    known = ", ".join(stacks()) or "none"
    raise ToolsError(f"unknown stack '{arg}' (ready-made: {known}). For a Debian package use apt:{arg}; "
                     f"for a kit directory give its path, e.g. ./{arg}")


def kind(entry: str) -> str:
    return "apt" if entry.startswith(APT_PREFIX) else "stack" if _STACK.fullmatch(entry) else "custom"


# The sandbox image is Docker Hardened Images Debian 13; `apt:` packages must exist in that release.
DEBIAN_SUITE = "trixie"
_MADISON = "https://api.ftp-master.debian.org/madison"


def _madison(pkg: str) -> object:
    """Debian's package index for one binary package in DEBIAN_SUITE (JSON). Raises OSError/ValueError."""
    url = f"{_MADISON}?{urllib.parse.urlencode({'package': pkg, 'f': 'json', 's': DEBIAN_SUITE})}"
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def debian_has(pkg: str) -> bool | None:
    """Does Debian (DEBIAN_SUITE) have a binary package of this name? None if it can't be checked now."""
    try:
        data = _madison(pkg)
    except (OSError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    # {pkg: {suite: {version: {"architectures": [...]}}}}; a source package alone isn't installable
    for d in data:
        suites = d.get(pkg) if isinstance(d, dict) else None
        for versions in (suites.values() if isinstance(suites, dict) else ()):
            for v in (versions.values() if isinstance(versions, dict) else ()):
                archs = v.get("architectures") if isinstance(v, dict) else None
                if isinstance(archs, list) and any(a != "source" for a in archs):
                    return True
    return False


def apt_spec(pkg: str) -> str:
    if not _apt_ok(pkg):
        raise ToolsError(f"'{pkg}' is not a valid Debian package name")
    # Retry only what can be transient (mirror or apt lock); if apt can't even plan the install
    # (unknown package, no candidate), fail at once with apt's own message.
    retry = ("for i in 1 2 3 4 5 6 7 8 9 10 11 12; do "
             "if apt-get -o DPkg::Lock::Timeout=60 update; then "
             f"apt-get -o DPkg::Lock::Timeout=60 install -s --no-install-recommends {pkg} >/dev/null || "
             f"{{ echo \"apt cannot install {pkg}\" >&2; exit 1; }}; "
             f"apt-get -o DPkg::Lock::Timeout=60 install -y --no-install-recommends {pkg} && exit 0; fi; "
             "sleep 5; done; exit 1")
    return f"""\
# syntax=docker/sandbox-kit:3
# Generated by cs (cs tools add apt:{pkg}); don't edit.
schemaVersion: "3"
kind: mixin
displayName: "Debian package {pkg}"
version: "1.0.0"

capabilities:
  - type: com.docker.sandbox/network-policy@1
    config:
      install:
        allow:
          - deb.debian.org
          - security.debian.org
          - dhi.io

  - type: com.docker.sandbox/lifecycle@1
    config:
      install:
        - command: sh -c '{retry}'
          description: "Install the Debian package {pkg}"
"""


def kit_dir(entry: str) -> Path:
    """The kit directory for an entry (generating it for apt packages). Raises ToolsError."""
    if entry.startswith(APT_PREFIX):
        pkg = entry[len(APT_PREFIX):]
        d = apt_kits_dir() / f"apt-{pkg}"
        spec = apt_spec(pkg)
        f = d / "spec.yaml"
        try:
            if not f.is_file() or f.read_text(encoding="utf-8") != spec:
                config.atomic_write(f, spec)
        except (OSError, UnicodeDecodeError) as e:
            raise ToolsError(f"can't write the kit for {entry}: {e}") from e
        return d
    if _STACK.fullmatch(entry):
        d = STACKS_DIR / entry
        if not (d / "spec.yaml").is_file():
            raise ToolsError(f"unknown stack '{entry}'")
        return d
    d = Path(entry)
    if not d.is_dir():
        raise ToolsError(f"{entry} is not a directory (any more)")
    return d


def _norm(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


def _same(a: str, b: str) -> bool:
    return os.path.normcase(_norm(a)) == os.path.normcase(_norm(b))


def applied(kits: list[str], entry: str) -> bool:
    """Is the entry among a sandbox's kits (the strings `sbx inspect` lists)? Stack kits are matched
    by where they live, not by full path: cs's install location can change. Apt kits live in the
    (stable) config dir, custom kits at their stored path."""
    if entry.startswith(APT_PREFIX):
        want = str(apt_kits_dir() / f"apt-{entry[len(APT_PREFIX):]}")
        return any(_same(k, want) for k in kits)
    if _STACK.fullmatch(entry):
        return any(_norm(k).endswith(f"/kit/stacks/{entry}") for k in kits)
    return any(_same(k, entry) for k in kits)


def entry_of(kit: str) -> str | None:
    """The stack or apt entry a sandbox kit string stands for (None for the dev-tools kit and custom kits)."""
    k = _norm(kit)
    m = re.search(r"/kit/stacks/([^/]+)$", k)
    if m and _STACK.fullmatch(m.group(1)):
        return m.group(1)
    base, _, last = k.rpartition("/")
    if last.startswith("apt-") and _same(base, str(apt_kits_dir())) and _apt_ok(last[4:]):
        return APT_PREFIX + last[4:]
    return None


def network_hosts(d: Path) -> list[tuple[str, str]]:
    """(phase, host) pairs a kit's spec.yaml allows in its network-policy capability: the `- host` items
    under `allow:` below `install:` / `runtime:`. A simple line parser, not a YAML parser."""
    try:
        lines = (d / "spec.yaml").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out: list[tuple[str, str]] = []
    in_net = False
    phase = ""
    in_allow = False
    for raw in lines:
        line = raw.split(" #", 1)[0].strip() if not raw.lstrip().startswith("#") else ""
        if not line:
            continue
        if line.startswith("- type:"):
            in_net = "network-policy" in line
            phase, in_allow = "", False
        elif not in_net:
            continue
        elif line in ("install:", "runtime:"):
            phase, in_allow = line[:-1], False
        elif line == "allow:":
            in_allow = True
        elif line.startswith("- ") and in_allow and phase:
            out.append((phase, line[2:].strip().strip("\"'")))
        elif not line.startswith("- "):
            in_allow = False
    return out
