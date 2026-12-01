from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from claude_sandbox import cli, config, sbx

runner = CliRunner()


@pytest.fixture
def launches(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "launch", lambda p, a, attach=True, mount=False, scan=True: calls.append((p, a, attach, mount, scan)))
    return calls


def test_open_argument_parsing(launches, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner.invoke(cli.app, ["open"])
    runner.invoke(cli.app, ["open", "--", "--continue"])
    runner.invoke(cli.app, ["open", "--resume", "abc"])
    runner.invoke(cli.app, ["open", str(tmp_path), "--", "--continue"])
    runner.invoke(cli.app, ["open", "-d", "--no-scan", "."])
    assert [(str(p), a, at, sc) for p, a, at, _, sc in launches] == [
        (".", [], True, True),
        (".", ["--continue"], True, True),
        (".", ["--resume", "abc"], True, True),
        (str(tmp_path), ["--continue"], True, True),
        (".", [], False, False),
    ]


def test_refuses_home_root_and_config(cfg):
    for p in (Path.home(), Path(Path.home().anchor), cfg, cfg.parent):
        with pytest.raises(typer.Exit):
            cli.check_project_path(p)


def test_accepts_normal_project(cfg, tmp_path):
    proj = tmp_path / "proj"  # tmp_path itself contains the (test) config dir
    proj.mkdir()
    assert cli.check_project_path(proj) == proj.resolve()


def test_refuses_folder_containing_config(cfg, tmp_path):
    with pytest.raises(typer.Exit):
        cli.check_project_path(tmp_path)


@pytest.mark.parametrize("url,repo", [
    ("git@github.com:org/repo.git", "org/repo"),
    ("https://github.com/org/repo", "org/repo"),
    ("https://user@github.com/org/repo.git", "org/repo"),
    ("ssh://git@github.com/org/re.po.git", "org/re.po"),
    ("https://gitlab.com/org/repo.git", None),
    ("https://github.com/org/repo/extra", None),
])
def test_github_url(url, repo):
    m = cli._GITHUB_URL.match(url)
    assert (m.group("repo") if m else None) == repo


class FakeSbx:
    def __init__(self, live=()):
        self.live = set(live)
        self.log = []

    def allowed_in_scope(self, scope):
        return set(self.live)

    def allow(self, host, sandbox=None):
        self.live.add(host)
        self.log.append(("allow", host, sandbox))

    def disallow(self, host, sandbox=None):
        self.live.discard(host)
        self.log.append(("rm", host, sandbox))


def test_reconcile_adds_and_revokes_only_its_own(cfg, monkeypatch):
    fake = FakeSbx(live={"manual.example.com"})
    for attr in ("allowed_in_scope", "allow", "disallow"):
        monkeypatch.setattr(sbx, attr, getattr(fake, attr))
    cli.reconcile("sandbox:box", ["a.example.com", "b.example.com"])
    assert fake.live == {"manual.example.com", "a.example.com", "b.example.com"}
    cli.reconcile("sandbox:box", ["b.example.com"])
    assert fake.live == {"manual.example.com", "b.example.com"}  # manual rule untouched
    assert ("rm", "a.example.com", "box") in fake.log
    assert config.load_state()["sandbox:box"] == ["b.example.com"]
