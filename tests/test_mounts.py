import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from claude_sandbox import cli, mounts, sbx

runner = CliRunner()


def run(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch, cfg):
    p = tmp_path / "proj"
    p.mkdir()
    run(p, "init", "-q", "-b", "main")
    run(p, "config", "user.name", "T")
    run(p, "config", "user.email", "t@example.com")
    (p / ".gitignore").write_text("data/\nout/\n", encoding="utf-8")
    (p / "data").mkdir()
    (p / "data" / "run1.csv").write_text("x", encoding="utf-8")
    (p / "tracked").mkdir()
    (p / "tracked" / "f.txt").write_text("f", encoding="utf-8")
    (p / "plain").mkdir()
    (p / "plain" / "g.txt").write_text("g", encoding="utf-8")
    run(p, "add", ".gitignore", "tracked/f.txt")
    run(p, "commit", "-q", "-m", "one")
    monkeypatch.chdir(p)
    return p.resolve()


def test_resolve_accepts_only_gitignored_folders_inside_the_project(project, tmp_path):
    assert mounts.resolve(project, "data") == "data"
    assert mounts.resolve(project, project / "data") == "data"
    (project / "data" / "sub").mkdir()
    assert mounts.resolve(project, "data/sub") == "data/sub"
    for bad, why in [("tracked", "committed"), ("plain", "isn't gitignored"), (".", "not the project itself"),
                     (str(tmp_path), "not inside the project"), ("missing", "not a directory")]:
        with pytest.raises(mounts.MountError, match=why):
            mounts.resolve(project, bad)
    (project / "out").mkdir()
    (project / "out" / "a b").mkdir()
    with pytest.raises(mounts.MountError, match="letters, digits"):
        mounts.resolve(project, "out/a b")


def test_read_write_spec_applied(project):
    assert mounts.read(project) == []
    mounts.write(project, ["data", "out/x"])
    mounts.mounts_file(project).write_text(mounts.mounts_file(project).read_text() + "../evil\n.git\ndata\n")
    assert mounts.read(project) == ["data", "out/x"]  # invalid and duplicate lines skipped
    assert mounts.spec(project, "data") == f"{project / 'data'}:/mnt/cs/data:ro"
    assert mounts.applied(["/c:/run/sandbox/source:ro", f"{project / 'data'}:/mnt/cs/data:ro"], "data")
    assert not mounts.applied([f"{project / 'data'}:/mnt/cs/data"], "data")  # writable doesn't count
    assert not mounts.applied([f"{project / 'data2'}:/mnt/cs/data2:ro"], "data")


def test_mount_commands(project, monkeypatch):
    monkeypatch.setattr(sbx, "name_for", lambda p: "claude-proj")  # never touch the real sbx
    monkeypatch.setattr(sbx, "get", lambda n: sbx.Sandbox(n, "running", ["/copy"]))
    monkeypatch.setattr(cli, "mode_of", lambda n: "clone")
    r = runner.invoke(cli.app, ["mount", "add", "data"])
    assert r.exit_code == 0, r.output
    assert mounts.read(project) == ["data"] and "cs rebuild" in r.output
    r = runner.invoke(cli.app, ["mount", "ls"])
    assert "data/  not in the sandbox yet (cs rebuild)" in r.output
    r = runner.invoke(cli.app, ["mount", "add", "plain"])
    assert r.exit_code != 0 and "gitignored" in r.output and mounts.read(project) == ["data"]
    (project / "data" / "sub").mkdir()
    r = runner.invoke(cli.app, ["mount", "add", "data/sub"])
    assert r.exit_code != 0 and "overlaps data/" in r.output
    r = runner.invoke(cli.app, ["mount", "add", "data"])
    assert r.exit_code == 0 and "already set up" in r.output
    r = runner.invoke(cli.app, ["mount", "rm", "./data/"])
    assert r.exit_code == 0 and mounts.read(project) == []
    r = runner.invoke(cli.app, ["mount", "rm", "data"])
    assert r.exit_code != 0 and "isn't mounted" in r.output


def test_mount_add_notes_non_clone_sandboxes(project, monkeypatch):
    monkeypatch.setattr(sbx, "name_for", lambda p: "claude-proj")
    monkeypatch.setattr(sbx, "get", lambda n: sbx.Sandbox(n, "running", [str(project)]))
    monkeypatch.setattr(cli, "mode_of", lambda n: "mount")
    r = runner.invoke(cli.app, ["mount", "add", "data"])
    assert r.exit_code == 0 and "--mount sandbox" in r.output and "cs rebuild` to apply" not in r.output


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlinks_cannot_widen_a_mount(project, tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    (project / "out").symlink_to(secret)  # gitignored name, but pointing outside the project
    with pytest.raises(mounts.MountError, match="not inside the project"):
        mounts.resolve(project, "out")
    with pytest.raises(mounts.MountError):
        mounts.resolve(project, "data/../tracked")  # resolves to a folder with committed files
    # added while it was a real folder, then swapped for a link: re-checked when the sandbox is created
    mounts.write(project, ["data"])
    shutil.rmtree(project / "data")
    (project / "data").symlink_to(secret)
    with pytest.raises(mounts.MountError):
        mounts.spec(project, "data")
    assert cli.mount_specs(project) == []


def test_bad_names_and_unreadable_file(project):
    assert not mounts.valid_rel("-x") and not mounts.valid_rel("a/-x") and mounts.valid_rel("a-x/b_y.z")
    assert mounts.overlaps("data", "data/sub") and mounts.overlaps("data/sub", "data")
    assert not mounts.overlaps("data", "data2")
    mounts.mounts_file(project).parent.mkdir(parents=True, exist_ok=True)
    mounts.mounts_file(project).write_bytes(b"\xff\xfe bad")
    with pytest.raises(mounts.MountError, match="fix or delete"):
        mounts.read(project)
    assert cli.read_mounts(project) == []  # launch keeps working


def test_create_passes_mounts_to_sbx(project, monkeypatch):
    mounts.write(project, ["data"])
    calls = []
    monkeypatch.setattr(sbx, "run", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(cli, "setup_sandbox_git", lambda n, p: None)
    monkeypatch.setattr(cli, "warn_remote_credentials", lambda p: None)
    cli.create("claude-proj", project, False, "claude")
    create = next(c for c in calls if c[0] == "create")
    i = create.index("--clone")
    assert create[i + 2] == f"{project / 'data'}:/mnt/cs/data:ro"


def test_link_mounts_links_present_and_warns_missing(project, monkeypatch):
    mounts.write(project, ["data", "out"])
    monkeypatch.setattr(sbx, "get", lambda n: sbx.Sandbox(n, "running", [f"{project / 'data'}:/mnt/cs/data:ro"]))
    calls = []
    monkeypatch.setattr(sbx, "run", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    warnings = []
    monkeypatch.setattr(cli, "warn", warnings.append)
    cli.link_mounts("claude-proj", project)
    assert calls == [("exec", "claude-proj", "sh", "-c", mounts.LINK_SCRIPT, "sh", "data")]  # only what's mounted
    assert any("out/ not mounted" in w and "cs rebuild" in w for w in warnings)


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="runs inside the Linux sandbox")
def test_link_script_in_a_checkout(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    run(repo, "init", "-q")
    (repo / "keep").mkdir()

    def link(*rels):
        return subprocess.run(["sh", "-c", mounts.LINK_SCRIPT, "sh", *rels], cwd=repo, capture_output=True,
                              text=True).stdout.split("\n")

    out = link("data", "nested/out", "keep")
    assert os.readlink(repo / "data") == "/mnt/cs/data"
    assert os.readlink(repo / "nested" / "out") == "/mnt/cs/nested/out"
    assert "exists keep" in out and not (repo / "keep").is_symlink()  # never replaces the agent's own folder
    link("data", "nested/out")  # idempotent
    exclude = (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert exclude.count("/data") == 1 and exclude.count("/nested/out") == 1
    (repo / "keep" / "k.txt").write_text("k")
    status = run(repo, "status", "--porcelain", "--untracked-files=all")
    assert status == "?? keep/k.txt"  # the links are invisible to git; the agent's own files are not
