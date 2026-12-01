"""Secret scanning with gitleaks (local binary, or the digest-pinned Docker image).

The scan always uses a cs-owned config (the default rules) and an empty ignore file, so a
repo's own .gitleaks.toml / .gitleaksignore / `gitleaks:allow` comments can't hide findings.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import exe

GITLEAKS_IMAGE = ("ghcr.io/gitleaks/gitleaks:v8.28.0"
                  "@sha256:cdbb7c955abce02001a9f6c9f602fb195b7fadc1e812065883f695d1eeaba854")
_CONFIG = "[extend]\nuseDefault = true\n"
_image_checked = False


class ScannerUnavailable(RuntimeError):
    pass


@dataclass
class Finding:
    rule: str
    file: str
    line: int
    commit: str  # empty for working-tree findings


def _local_gitleaks() -> str | None:
    gl = exe.find("gitleaks")
    if not gl:
        return None
    # Older gitleaks (e.g. Ubuntu's 8.16) lacks the `git`/`dir` subcommands and some flags.
    p = subprocess.run([gl, "git", "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode == 0 and "--gitleaks-ignore-path" in out and "--ignore-gitleaks-allow" in out:
        return gl
    return None


def _ensure_image() -> None:
    """Pull the pinned image (with visible output) if it isn't present yet."""
    global _image_checked
    if _image_checked:
        return
    if subprocess.run([exe.require("docker"), "image", "inspect", GITLEAKS_IMAGE], capture_output=True).returncode != 0:
        print(f"Pulling {GITLEAKS_IMAGE} ...", flush=True)
        if subprocess.run([exe.require("docker"), "pull", GITLEAKS_IMAGE]).returncode != 0:
            raise ScannerUnavailable(f"could not pull {GITLEAKS_IMAGE}")
    _image_checked = True


def _run(mode: str, repo: Path, work: Path) -> None:
    (work / "gitleaks.toml").write_text(_CONFIG, encoding="utf-8")
    (work / "empty.ignore").write_text("", encoding="utf-8")
    local = _local_gitleaks()
    report = f"{mode}.json"
    mode_flags = ["--log-opts=--all"] if mode == "git" else []
    common = ["--redact", "--no-banner", "--exit-code", "0", "--report-format", "json",
              "--ignore-gitleaks-allow", *mode_flags]
    if local:
        cmd = [local, mode, str(repo), *common, "--config", str(work / "gitleaks.toml"),
               "--gitleaks-ignore-path", str(work / "empty.ignore"), "--report-path", str(work / report)]
        env = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor",
               "GIT_CONFIG_VALUE_0": "false"}
    elif exe.find("docker"):
        _ensure_image()
        user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        cmd = [exe.require("docker"), "run", "--rm", *user, "-v", f"{repo}:/repo:ro", "-v", f"{work}:/out",
               GITLEAKS_IMAGE, mode, "/repo", *common, "--config", "/out/gitleaks.toml",
               "--gitleaks-ignore-path", "/out/empty.ignore", "--report-path", f"/out/{report}"]
        env = None
    else:
        raise ScannerUnavailable("install gitleaks (https://github.com/gitleaks/gitleaks) or Docker to scan for secrets")
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    if proc.returncode != 0:
        raise ScannerUnavailable(f"gitleaks failed: {(proc.stderr or proc.stdout).strip()[-500:]}")


def scan(repo: Path, history: bool = True, worktree: bool = False) -> list[Finding]:
    """Scan git history over all refs (what a clone-mode sandbox receives) and/or the
    working tree. Raises ScannerUnavailable if the scan can't be completed."""
    repo = repo.resolve()
    findings: list[Finding] = []
    try:
        with tempfile.TemporaryDirectory(prefix="cs-scan-") as tmp:
            work = Path(tmp)
            for mode, enabled in (("git", history), ("dir", worktree)):
                if not enabled:
                    continue
                _run(mode, repo, work)
                report = work / f"{mode}.json"
                data = json.loads(report.read_text(encoding="utf-8") or "[]") if report.exists() else []
                for f in data or []:
                    file = str(f.get("File", ""))
                    for prefix in ("/repo/", str(repo) + os.sep):
                        if file.startswith(prefix):
                            file = file[len(prefix):]
                    findings.append(Finding(str(f.get("RuleID", "?")), file, int(f.get("StartLine", 0) or 0),
                                            str(f.get("Commit", ""))[:8]))
    except ScannerUnavailable:
        raise
    except (OSError, ValueError, TypeError, AttributeError) as e:
        raise ScannerUnavailable(f"scan failed: {e}") from e
    seen, unique = set(), []
    for f in findings:
        key = (f.rule, f.file, f.line, f.commit)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique
