import json
import os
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
    monkeypatch.setattr(cli, "launch", lambda p, a, attach=True, mount=False, scan=True, agent=None, dry_run=False, permission_mode=None: calls.append((p, a, attach, mount, scan)))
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
    assert "Pushed:  not updated" in capsys.readouterr().err
    cli.report_fast_forward("ff main")
    assert "Pushed:  main fast-forwarded" in capsys.readouterr().err
    cli.report_fast_forward("uptodate main")
    assert "Pushed:  main is up to date" in capsys.readouterr().err
    cli.report_fast_forward("dirty evil\x1b]0;pwned\x07")  # the branch name comes from inside the sandbox
    err = capsys.readouterr().err
    assert "not updated: the agent has uncommitted changes" in err and "\x1b" not in err and "\x07" not in err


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
    assert cli.resolve_project(plain, require_repo=True, offer_init=True) == plain.resolve()
    assert (plain / ".git").is_dir()
    other = tmp_path / "other"
    other.mkdir()
    _answers(monkeypatch, False)
    with pytest.raises(typer.Exit):
        cli.resolve_project(other, require_repo=True, offer_init=True)
    assert not (other / ".git").exists()
    _answers(monkeypatch, True)  # without offer_init the plain error stays, even if the user would say yes
    with pytest.raises(typer.Exit):
        cli.resolve_project(other, require_repo=True)
    assert not (other / ".git").exists()


def test_self_update_refuses_source_checkout_and_bad_ref(monkeypatch):
    monkeypatch.setattr(cli, "_editable_install", lambda: True)
    r = runner.invoke(cli.app, ["self-update"])
    assert r.exit_code != 0 and "source checkout" in r.output
    monkeypatch.setattr(cli, "_editable_install", lambda: False)
    r = runner.invoke(cli.app, ["self-update", "--ref", "main; rm -rf /"])
    assert r.exit_code != 0 and "invalid ref" in r.output


@pytest.mark.parametrize("ref", ["v0.2.0", "refs/pull/1/head", "a" * 40, "main", "feature/x"])
def test_self_update_ref_accepted(monkeypatch, ref):
    monkeypatch.setattr(cli, "_editable_install", lambda: False)
    monkeypatch.setattr(cli, "_is_windows", lambda: True)  # stops after validation, no uv
    r = runner.invoke(cli.app, ["self-update", "--ref", ref])
    assert r.exit_code == 0 and "invalid ref" not in r.output


@pytest.mark.parametrize("ref", ["-x", "a b", "a@b", "a#b", "..", "a/", "a..b", "a//b"])
def test_self_update_ref_rejected(monkeypatch, ref):
    monkeypatch.setattr(cli, "_editable_install", lambda: False)
    r = runner.invoke(cli.app, ["self-update", "--ref", ref])
    assert r.exit_code != 0 and "invalid ref" in r.output


class _Run:
    """Fake subprocess.run for self-update: records calls, answers uv/cs/git queries."""

    def __init__(self, install_rc=0, tools="/tools", bindir="/bindir"):
        self.calls, self.install_rc, self.tools, self.bindir = [], install_rc, tools, bindir

    def __call__(self, args, **k):
        self.calls.append(list(args))
        out, rc = "", 0
        if args[1:3] == ["tool", "dir"]:
            out = self.bindir if "--bin" in args else self.tools
        elif args[1:3] == ["tool", "install"]:
            rc = self.install_rc
        elif args[-1] == "--version":
            out = "cs 9.9.9"
        elif args[1] == "ls-remote":
            out = "a" * 40 + "\trefs/heads/main\n"
        return type("R", (), {"returncode": rc, "stdout": out, "stderr": ""})()


def _update_env(monkeypatch, run):
    monkeypatch.setattr(cli, "_editable_install", lambda: False)
    monkeypatch.setattr(cli, "_is_windows", lambda: False)
    monkeypatch.setattr(cli.exe, "find", lambda n: f"/bin/{n}")
    monkeypatch.setattr(cli.subprocess, "run", run)
    # pretend this module lives under uv's tool dir
    monkeypatch.setattr(cli, "__file__", "/tools/claude-sandbox/lib/cli.py")


def test_self_update_runs_uv_and_checks_new_binary(monkeypatch):
    run = _Run()
    _update_env(monkeypatch, run)
    r = runner.invoke(cli.app, ["self-update", "--ref", "v0.2.0"])
    assert r.exit_code == 0, r.output
    install = next(c for c in run.calls if c[1:3] == ["tool", "install"])
    assert install[0] == "/bin/uv" and install[-1].endswith("@v0.2.0") and "--quiet" not in install
    assert ["/bin/uv", "tool", "dir", "--bin"] in run.calls
    # _is_windows is patched False, so the binary is `cs`; only separators differ on Windows runners
    assert any(c[-1] == "--version" and c[0].replace("\\", "/") == "/bindir/cs" for c in run.calls)
    assert "cs 9.9.9" in r.output and "a" * 12 in r.output


def test_self_update_uv_missing_prints_installer(monkeypatch):
    _update_env(monkeypatch, _Run())
    monkeypatch.setattr(cli.exe, "find", lambda n: None)
    r = runner.invoke(cli.app, ["self-update"])
    assert r.exit_code != 0 and "re-run the installer" in r.output and "install.sh" in r.output


def test_self_update_uv_failure_prints_recovery(monkeypatch):
    _update_env(monkeypatch, _Run(install_rc=2))
    r = runner.invoke(cli.app, ["self-update", "--ref", "v1"])
    assert r.exit_code == 2 and "re-run the installer" in r.output and "CS_REF=v1" in r.output


def test_self_update_refuses_when_not_a_uv_tool(monkeypatch):
    run = _Run(tools="/somewhere/else")
    _update_env(monkeypatch, run)
    r = runner.invoke(cli.app, ["self-update"])
    assert r.exit_code != 0 and "re-run the installer" in r.output
    assert not any(c[1:3] == ["tool", "install"] for c in run.calls)


def test_self_update_windows_prints_installer_and_skips_uv(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_editable_install", lambda: False)
    monkeypatch.setattr(cli, "_is_windows", lambda: True)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: calls.append(a))
    r = runner.invoke(cli.app, ["self-update", "--ref", "v0.2.0"])
    assert r.exit_code == 0 and not calls
    assert "irm " in r.output and "install.ps1 | iex" in r.output and "$env:CS_REF = 'v0.2.0'" in r.output
    r = runner.invoke(cli.app, ["self-update"])
    assert r.exit_code == 0 and "CS_REF" not in r.output


# ---- initial commit: hardening -----------------------------------------------------

def _commit_flow(monkeypatch, proj, *answers):
    _answers(monkeypatch, *answers)
    cli.offer_initial_commit(proj)
    return _git(proj, "ls-files").splitlines()


def test_initial_commit_unstages_already_staged_secret(cfg, tmp_path, monkeypatch):
    proj = _fresh_repo(tmp_path)
    _git(proj, "add", ".env")
    committed = _commit_flow(monkeypatch, proj, True, True)
    assert ".env" not in committed and "main.py" in committed


def test_initial_commit_final_guard(cfg, tmp_path, monkeypatch):
    proj = _fresh_repo(tmp_path)
    _answers(monkeypatch, False, True, False)  # no gitignore, create commit, "commit anyway?" no
    with pytest.raises(typer.Exit):
        cli.offer_initial_commit(proj)
    assert _git(proj, "rev-parse", "-q", "--verify", "HEAD") == ""
    assert _git(proj, "ls-files") == ""  # nothing left staged either
    committed = _commit_flow(monkeypatch, proj, False, True, True)  # yes to anyway
    assert ".env" in committed


@pytest.mark.parametrize("name", ["a[1].env", "x*.env", "#hash.env", "my token "])
def test_initial_commit_escapes_special_names(cfg, tmp_path, monkeypatch, name):
    if (name.endswith(" ") or "*" in name) and os.name == "nt":
        pytest.skip("trailing space or '*' is invalid on Windows")
    proj = _fresh_repo(tmp_path)
    (proj / name).write_text("x", encoding="utf-8")
    _git(proj, "add", "--", name)
    committed = _commit_flow(monkeypatch, proj, True, True)
    assert name not in committed and ".env" not in committed
    assert "main.py" in committed


def test_gitignore_entry_escaping():
    assert cli._gitignore_entry("a[1].env") == "/a\\[1\\].env"
    assert cli._gitignore_entry("x*.env") == "/x\\*.env"
    assert cli._gitignore_entry("#a") == "/\\#a"
    assert cli._gitignore_entry("a  ") == "/a\\ \\ "


def test_special_names_hidden_from_status_after_ignore(cfg, tmp_path):
    proj = _fresh_repo(tmp_path)
    names = ["a[1].env", "#h.env"] + ([] if os.name == "nt" else ["x*.env"])  # '*' is invalid on Windows
    for n in names:
        (proj / n).write_text("x", encoding="utf-8")
    assert cli._add_to_gitignore(proj, names) == names
    status = _git(proj, "status", "--porcelain", "--untracked-files=all")
    assert all(n not in status for n in names)


@pytest.mark.skipif(os.name == "nt", reason="trailing space names are invalid on Windows")
def test_trailing_space_name_ignored(cfg, tmp_path):
    proj = _fresh_repo(tmp_path)
    (proj / "key ").write_text("x", encoding="utf-8")
    assert cli._add_to_gitignore(proj, ["key "]) == ["key "]
    assert "key " not in _git(proj, "status", "--porcelain", "--untracked-files=all")


def test_gitignore_newline_name_and_symlink(cfg, tmp_path, capsys):
    proj = _fresh_repo(tmp_path)
    assert cli._add_to_gitignore(proj, ["a\nb.env"]) == []
    assert not (proj / ".gitignore").exists()
    target = tmp_path / "real_ignore"
    target.write_text("x\n", encoding="utf-8")
    try:
        (proj / ".gitignore").symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert cli._add_to_gitignore(proj, [".env"]) == []
    assert target.read_text(encoding="utf-8") == "x\n"
    assert "symlink" in capsys.readouterr().err


def test_gitignore_without_trailing_newline_and_non_utf8(cfg, tmp_path):
    proj = _fresh_repo(tmp_path)
    (proj / ".gitignore").write_bytes(b"# caf\xe9\nbuild")
    assert cli._add_to_gitignore(proj, [".env"]) == [".env"]
    assert (proj / ".gitignore").read_bytes() == b"# caf\xe9\nbuild\n/.env\n"


@pytest.mark.parametrize("rel,sensitive", [
    ("secrets/prod.json", True), ("config/.ssh/id", True), ("a/.aws/config", True),
    ("x/private/notes.txt", True), ("home/.docker/config.json", True), ("a/.gnupg/pubring", True),
    (".git-credentials", True), (".htpasswd", True), ("app.keystore", True), ("x.tfvars.json", True),
    ("serviceAccountKey.json", True), ("api_token.txt", True), ("my-password.txt", True),
    ("a.asc", True), ("a.gpg", True), (".dockercfg", True), ("a.ppk", True), ("AuthKey.p8", True),
    (".boto", True), (".vault_pass", True), ("db.kdbx", True), ("wp-config.php", True),
    ("credentials.sample.json", False), ("secrets/prod.json.example", False),
    ("token.example.txt", False), ("src/private_api.py", False),
])
def test_looks_sensitive_extended(rel, sensitive):
    assert cli._looks_sensitive(rel) is sensitive


def test_initial_commit_nested_secret_dirs_ignored(cfg, tmp_path, monkeypatch):
    proj = _fresh_repo(tmp_path)
    for d, f in (("secrets", "prod.json"), ("config/.ssh", "id")):
        (proj / d).mkdir(parents=True)
        (proj / d / f).write_text("x", encoding="utf-8")
    committed = _commit_flow(monkeypatch, proj, True, True)
    assert not any("secrets" in c or ".ssh" in c for c in committed)


def test_initial_commit_prompt_mentions_limits(cfg, tmp_path, monkeypatch, capsys):
    proj = _fresh_repo(tmp_path)
    _commit_flow(monkeypatch, proj, True, True)
    err = capsys.readouterr().err
    assert "heuristic" in err and "hooks" in err and "gitleaks" in err


def test_initial_commit_bulky_warning(cfg, tmp_path, monkeypatch, capsys):
    proj = _fresh_repo(tmp_path)
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
    committed = _commit_flow(monkeypatch, proj, True, True)
    assert "node_modules/pkg/index.js" in committed  # a warning, not a block
    assert "node_modules/" in capsys.readouterr().err


def test_initial_commit_failure_restores_index(cfg, tmp_path, monkeypatch):
    proj = _fresh_repo(tmp_path)
    (proj / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")  # drop identity
    empty_home = tmp_path / "home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for v in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(cli, "_to_commit", lambda p: ["main.py"])
    _answers(monkeypatch, True)
    with pytest.raises(typer.Exit):
        cli.offer_initial_commit(proj)
    assert _git(proj, "rev-parse", "-q", "--verify", "HEAD") == ""
    assert _git(proj, "ls-files") == ""


def test_sync_in_plain_folder_does_not_offer_git_init(cfg, tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    asked = []
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: asked.append(a) or True)
    r = runner.invoke(cli.app, ["sync", str(plain)])
    assert r.exit_code != 0 and not asked and not (plain / ".git").exists()


def test_open_permission_mode_flag(cfg, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "launch", lambda p, a, **kw: calls.append(kw.get("permission_mode")))
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(cli.app, ["open", "--permission-mode", "plan"]).exit_code == 0
    assert runner.invoke(cli.app, ["open"]).exit_code == 0
    assert calls == ["plan", None]  # validation happens in launch (see test_bad_permission_mode_fails_before_creating)


def test_sync_hands_over_then_fetches(cfg, tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "-C", str(proj), "init", "-q"], check=True)
    monkeypatch.setattr(cli, "resolve_project", lambda p, **kw: proj)
    monkeypatch.setattr(sbx, "name_for", lambda p: "claude-proj")
    monkeypatch.setattr(sbx, "get", lambda n: sbx.Sandbox(n, "running", []))
    monkeypatch.setattr(config, "sandbox_record", lambda n: {"mode": "clone", "copy": str(tmp_path / "copy"),
                                                             "project": str(proj), "agent": "claude"})
    monkeypatch.setattr(cli, "warn_uncommitted", lambda p: None)
    calls = []
    monkeypatch.setattr(cli, "sync_clone", lambda n, p, c: calls.append("sync"))
    monkeypatch.setattr(cli, "fetch_from_sandbox", lambda name, restart=False: calls.append(("fetch", restart)) or [])
    monkeypatch.setattr(cli, "report_fetched",
                        lambda name, project, before, merged=None: calls.append(("report", before, merged)))
    monkeypatch.setattr(cli, "plan_merge", lambda name, project: ("dev", "ff", "a", "b"))
    monkeypatch.setattr(cli, "merge_current", lambda name, project, plan: calls.append(("merge", plan[0])))
    r = runner.invoke(cli.app, ["sync"])
    assert r.exit_code == 0, r.output
    # hand over first; never restart (keeps an open session alive); report against the pre-fetch state,
    # leaving out the branch it then fast-forwards
    assert calls == ["sync", ("fetch", False), ("report", {}, "dev"), ("merge", "dev")]

    def broken(name, restart=False):
        raise cli.FetchError("daemon down")
    monkeypatch.setattr(cli, "fetch_from_sandbox", broken)
    r = runner.invoke(cli.app, ["sync"])
    assert r.exit_code != 0 and "Fetched: failed: daemon down" in r.output
