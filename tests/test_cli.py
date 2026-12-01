import json
import subprocess
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from claude_sandbox import cli, config, sbx
from claude_sandbox import scan as scanner

runner = CliRunner()


@pytest.fixture
def launches(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "launch", lambda p, a, attach=True, mount=False, scan=True, agent=None, dry_run=False: calls.append((p, a, attach, mount, scan)))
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
    for p in (Path.home(), Path(Path.home().anchor), Path(cfg.anchor), cfg, cfg.parent):
        with pytest.raises(typer.Exit):
            cli.check_project_path(p)


def test_refuses_newline_paths(cfg, tmp_path):
    with pytest.raises(typer.Exit):
        cli.check_project_path(tmp_path / "a\nb")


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
    assert config.load_state()["rules"]["sandbox:box"] == ["b.example.com"]


def _patch_fake(monkeypatch, fake):
    for attr in ("allowed_in_scope", "allow", "disallow"):
        monkeypatch.setattr(sbx, attr, getattr(fake, attr))


def test_reconcile_manual_and_desired_then_unlisted(cfg, monkeypatch):
    fake = FakeSbx(live={"both.example.com"})  # allowed by hand, and also listed
    _patch_fake(monkeypatch, fake)
    cli.reconcile("sandbox:box", ["both.example.com"])
    assert fake.log == []  # nothing added: it was already live
    assert config.load_state()["rules"].get("sandbox:box", []) == []  # and not recorded as ours
    cli.reconcile("sandbox:box", [])
    assert fake.live == {"both.example.com"}  # manual rule untouched
    assert not any(op == "rm" for op, *_ in fake.log)


def test_reconcile_keeps_recorded_and_saves_progress(cfg, monkeypatch):
    fake = FakeSbx()
    _patch_fake(monkeypatch, fake)
    cli.reconcile("sandbox:box", ["a.example.com"])
    cli.reconcile("sandbox:box", ["a.example.com", "b.example.com"])
    assert config.load_state()["rules"]["sandbox:box"] == ["a.example.com", "b.example.com"]

    def boom(host, sandbox=None):
        raise sbx.SbxError("nope")
    monkeypatch.setattr(sbx, "disallow", boom)
    with pytest.raises(sbx.SbxError):
        cli.reconcile("sandbox:box", [])
    assert config.load_state()["rules"]["sandbox:box"] == ["a.example.com", "b.example.com"]  # still tracked


def test_state_migration_from_flat_format(cfg):
    config.STATE_FILE.write_text(json.dumps({"global": ["a.example.com"], "sandbox:x": ["b.example.com"]}),
                                 encoding="utf-8")
    st = config.load_state()
    assert st == {"rules": {"global": ["a.example.com"], "sandbox:x": ["b.example.com"]}, "sandboxes": {}}
    config.record_sandbox("claude-x", cfg, "clone", config.repos_dir() / "copy")
    assert config.load_state()["rules"]["global"] == ["a.example.com"]
    assert config.sandbox_record("claude-x")["mode"] == "clone"
    config.forget_sandbox("claude-x")
    assert config.sandbox_record("claude-x") is None


def test_name_for_uses_record_first(cfg, tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    config.record_sandbox("claude-custom", proj, "mount", None)
    monkeypatch.setattr(sbx, "list_sandboxes", lambda: [])
    assert sbx.name_for(proj) == "claude-custom"
    other = tmp_path / "other"
    other.mkdir()
    assert sbx.name_for(other) == "claude-other"


def test_dot_routes_to_open(launches, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    r = runner.invoke(cli.app, ["."])
    assert r.exit_code == 0, r.output
    r = runner.invoke(cli.app, ["sub", "--", "--continue"])
    assert r.exit_code == 0, r.output
    assert [(str(p), a) for p, a, *_ in launches] == [(".", []), ("sub", ["--continue"])]
    r = runner.invoke(cli.app, ["nonexistent-dir"])
    assert r.exit_code != 0 and len(launches) == 2


@pytest.mark.parametrize("spec,expected", [
    ("8000", "8000:8000"), ("5433:5432", "5433:5432"), ("53/udp", "53:53/udp"), ("65535", "65535:65535"),
])
def test_port_spec_ok(spec, expected):
    assert cli.parse_port_spec(spec) == expected


@pytest.mark.parametrize("spec", ["0", "65536", "99999", "80:0", "a", "80/xyz", "", "1:2:3", "-1"])
def test_port_spec_rejects(spec):
    with pytest.raises(ValueError):
        cli.parse_port_spec(spec)


def test_service_names():
    assert cli.validate_services(["web", "db-1", "a_b.c"]) == ["web", "db-1", "a_b.c"]
    for bad in ("-d", "--build", "a b", "a;b", "", ".x"):
        with pytest.raises(ValueError):
            cli.validate_services([bad])


def test_resolve_project(cfg, tmp_path):
    repo = tmp_path / "repo"
    (repo / "sub" / "deep").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert cli.resolve_project(repo / "sub" / "deep") == repo.resolve()
    plain = tmp_path / "plain"
    plain.mkdir()
    assert cli.resolve_project(plain) == plain.resolve()  # allowed (mount mode)
    with pytest.raises(typer.Exit):
        cli.resolve_project(plain, require_repo=True)
    with pytest.raises(typer.Exit):
        cli.resolve_project(tmp_path / "missing")


def test_fast_forward_report(capsys):
    cli.report_fast_forward("diverged main")
    assert "merge or rebase" in capsys.readouterr().err
    cli.report_fast_forward("ff main")
    assert "fast-forwarded" in capsys.readouterr().err


@pytest.mark.parametrize("answer,aborts", [(False, True), (True, False)])
def test_scan_failure_asks_before_creating(cfg, tmp_path, monkeypatch, answer, aborts):
    def boom(*a, **k):
        raise scanner.ScannerUnavailable("no docker")
    monkeypatch.setattr(scanner, "scan", boom)
    asked = []
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: asked.append(a) or answer)
    if aborts:
        with pytest.raises(typer.Exit):
            cli.precreate_scan(tmp_path, mount=False)
    else:
        cli.precreate_scan(tmp_path, mount=False)
    assert asked


def test_scan_skipped_when_disabled(cfg, tmp_path, monkeypatch):
    config.CONFIG_FILE.write_text("scan_on_create = false\n", encoding="utf-8")
    monkeypatch.setattr(scanner, "scan", lambda *a, **k: pytest.fail("scan must not run"))
    cli.precreate_scan(tmp_path, mount=False)


def test_shell_quote_only_when_needed():
    for windows in (True, False):
        assert cli.shell_quote("topic/x", windows=windows) == "topic/x"
        assert cli.shell_quote("--name", windows=windows) == "--name"
        assert cli.shell_quote("shell(gh api)", windows=windows) == "'shell(gh api)'"
        assert cli.shell_quote("$(id)", windows=windows) == "'$(id)'"
    assert cli.shell_quote("it's", windows=True) == "'it''s'"
    assert cli.shell_quote("", windows=True) == "''"


def test_shell_quote_powershell_specials():
    assert cli.shell_quote("a,b", windows=True) == "'a,b'"
    assert cli.shell_quote("@x", windows=True) == "'@x'"


# ---- initial commit / git init offer -------------------------------------------------

import subprocess as _sp


def _git(path, *args):
    return _sp.run(["git", "-C", str(path), *args], capture_output=True, text=True).stdout.strip()


def _fresh_repo(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    _git(proj, "init", "-q")
    _git(proj, "config", "user.name", "T")
    _git(proj, "config", "user.email", "t@example.com")
    (proj / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (proj / ".env").write_text("SECRET=x\n", encoding="utf-8")
    (proj / ".env.example").write_text("SECRET=\n", encoding="utf-8")
    return proj


def _answers(monkeypatch, *answers):
    it = iter(answers)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: next(it))


@pytest.mark.parametrize("rel,sensitive", [
    (".env", True), ("config/.env.local", True), ("prod.env", True), ("server.key", True),
    ("certs/site.pem", True), ("id_rsa", True), ("terraform.tfstate", True), ("vars.tfvars", True),
    ("credentials.json", True), ("app/client_secret.json", True), (".npmrc", True),
    (".env.example", False), (".env.sample", False), ("main.py", False), ("README.md", False),
    ("keys.py", False),
])
def test_looks_sensitive(rel, sensitive):
    assert cli._looks_sensitive(rel) is sensitive


def test_initial_commit_ignores_secrets_and_commits(cfg, tmp_path, monkeypatch):
    proj = _fresh_repo(tmp_path)
    _answers(monkeypatch, True, True)  # add to .gitignore, then commit
    cli.offer_initial_commit(proj)
    committed = _git(proj, "ls-files").splitlines()
    assert "main.py" in committed and ".env.example" in committed and ".gitignore" in committed
    assert ".env" not in committed
    assert "/.env" in (proj / ".gitignore").read_text(encoding="utf-8")


def test_initial_commit_declined_or_noninteractive_stops(cfg, tmp_path, monkeypatch):
    proj = _fresh_repo(tmp_path)
    _answers(monkeypatch, False, False)
    with pytest.raises(typer.Exit):
        cli.offer_initial_commit(proj)
    assert _git(proj, "rev-parse", "-q", "--verify", "HEAD") == ""
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    with pytest.raises(typer.Exit):
        cli.offer_initial_commit(proj)


def test_offer_git_init_for_plain_folder(cfg, tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    _answers(monkeypatch, True)
    assert cli.resolve_project(plain, require_repo=True) == plain.resolve()
    assert (plain / ".git").is_dir()
    other = tmp_path / "other"
    other.mkdir()
    _answers(monkeypatch, False)
    with pytest.raises(typer.Exit):
        cli.resolve_project(other, require_repo=True)
    assert not (other / ".git").exists()
