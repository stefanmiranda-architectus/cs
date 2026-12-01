"""Secret scanning with gitleaks (local binary, or the pinned Docker image)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

GITLEAKS_IMAGE = "ghcr.io/gitleaks/gitleaks:v8.28.0"


class ScannerUnavailable(RuntimeError):
    pass


@dataclass
class Finding:
    rule: str
    file: str
    line: int
    commit: str  # empty for working-tree findings


def _local_gitleaks() -> str | None:
    exe = shutil.which("gitleaks")
    # Older gitleaks (e.g. Ubuntu's 8.16) lacks the `git`/`dir` subcommands.
    if exe and subprocess.run([exe, "git", "--help"], capture_output=True).returncode == 0:
        return exe
    return None


def _run(mode: str, repo: Path, out_dir: Path) -> None:
    flags = ["--redact", "--no-banner", "--exit-code", "0", "--report-format", "json"]
    exe = _local_gitleaks()
    if exe:
        cmd = [exe, mode, str(repo), *flags, "--report-path", str(out_dir / f"{mode}.json")]
    elif shutil.which("docker"):
        user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        cmd = ["docker", "run", "--rm", *user,
               "-v", f"{repo}:/repo:ro", "-v", f"{out_dir}:/out",
               GITLEAKS_IMAGE, mode, "/repo", *flags, "--report-path", f"/out/{mode}.json"]
    else:
        raise ScannerUnavailable("install gitleaks (https://github.com/gitleaks/gitleaks) or Docker to scan for secrets")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ScannerUnavailable(f"gitleaks failed: {(proc.stderr or proc.stdout).strip()[-500:]}")


def scan(repo: Path, history: bool = True, worktree: bool = False) -> list[Finding]:
    """Scan git history (what a clone-mode sandbox receives) and/or the working tree."""
    repo = repo.resolve()
    findings: list[Finding] = []
    with tempfile.TemporaryDirectory(prefix="cs-scan-") as tmp:
        out = Path(tmp)
        for mode, enabled in (("git", history), ("dir", worktree)):
            if not enabled:
                continue
            _run(mode, repo, out)
            report = out / f"{mode}.json"
            data = json.loads(report.read_text() or "[]") if report.exists() else []
            for f in data or []:
                file = str(f.get("File", ""))
                for prefix in ("/repo/", str(repo) + os.sep):
                    if file.startswith(prefix):
                        file = file[len(prefix):]
                findings.append(Finding(str(f.get("RuleID", "?")), file, int(f.get("StartLine", 0) or 0),
                                        str(f.get("Commit", ""))[:8]))
    # de-duplicate (same secret can be reported per commit and per mode)
    seen, unique = set(), []
    for f in findings:
        key = (f.rule, f.file, f.line, f.commit)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique
