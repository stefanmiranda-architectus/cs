import os
import json
import subprocess
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from claude_sandbox import agents, cli, config, exe, repocopy, sbx
from claude_sandbox import envsecrets as secrets

runner = CliRunner()


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class World:
    """A fake sbx: records every call, remembers created sandboxes."""

    def __init__(self):
        self.boxes: dict[str, list[str]] = {}
        self.calls: list[tuple] = []
        self.attached: list[list[str]] = []

    def run(self, *args, capture=False, check=True, input_=None):
        self.calls.append(args)
        if args[0] == "create":
            self.boxes[args[args.index("--name") + 1]] = list(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def list_sandboxes(self):
        return [sbx.Sandbox(n, "running", []) for n in self.boxes]

    def creates(self):
        return [c for c in self.calls if c[0] == "create"]

    def execs(self):
        return [c[2:] for c in self.calls if c[0] == "exec"]


@pytest.fixture
def world(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("CS_CACHE_DIR", str(tmp_path / "cache"))
    w = World()
    proj = tmp_path / "proj"
    proj.mkdir()
    git(proj, "init", "-q", "-b", "main")
    git(proj, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-q", "--allow-empty", "-m", "one")
    w.project = proj
    monkeypatch.setattr(sbx, "run", w.run)
    monkeypatch.setattr(sbx, "list_sandboxes", w.list_sandboxes)
    monkeypatch.setattr(sbx, "exec_", lambda *a: w.attached.append(list(a)))
    monkeypatch.setattr(sbx, "deny_methods", lambda host, name, methods="": True)
    monkeypatch.setattr(sbx, "secret_names", lambda scope=None: set())
    monkeypatch.setattr(cli, "sync_domains", lambda *a: None)
    monkeypatch.setattr(cli, "precreate_scan", lambda *a: None)
    return w


def test_agent_catalogue():
    assert agents.AGENTS == ("claude", "copilot")
    assert agents.SERVICES == {"claude": "anthropic", "copilot": "copilot"}


def test_create_args_per_agent(tmp_path):
    kit = Path("/kit")
    claude = agents.create_args("claude", "n", kit, ["--clone", "/copy"])
    assert claude == ["create", "claude", "--kit", str(kit), "--name", "n", "--clone", "/copy"]
    cp = agents.create_args("copilot", "n", kit, ["--clone", "/copy"])
    assert cp[:2] == ["create", "copilot"]
    assert ["--env", "COPILOT_CUSTOM_INSTRUCTIONS_DIRS=/etc/cs-agent"] == cp[cp.index("--env"):cp.index("--env") + 2]
    assert cp[-2:] == ["--clone", "/copy"]


def test_run_flags_and_args_per_agent():
    assert agents.run_flags("claude") == []
    assert agents.agent_args("claude", ["--continue"]) == ["--continue"]
    assert agents.agent_args("claude", []) == []
    assert agents.run_flags("copilot") == ["--env", "COPILOT_CUSTOM_INSTRUCTIONS_DIRS=/etc/cs-agent"]
    args = agents.agent_args("copilot", ["--continue"])
    assert args[0] == "--deny-tool"  # sbx only passes extra args through when the first starts with '-'
    assert args[-1] == "--continue"
    rules = args[1:-1:2]
    assert args[1:-1:2] == list(agents.COPILOT_DENY_TOOLS) and set(args[0:-1:2]) == {"--deny-tool"}
    for needed in ("shell(terraform plan)", "shell(terraform apply)", "shell(terraform destroy)", "shell(gh secret)",
                   "shell(gh release)", "shell(gh api)", "shell(gh auth)", "shell(env)", "shell(printenv)",
                   "write(.env)"):
        assert needed in rules


def test_launch_claude_by_default(world):
    cli.launch(world.project, [])
    (create,) = world.creates()
    assert create[:2] == ("create", "claude") and "--env" not in create and "--clone" in create
    name = create[create.index("--name") + 1]
    assert config.sandbox_record(name)["agent"] == "claude"
    assert world.execs() and not any(e[:1] == ("copilot",) for e in world.execs())
    # default claude_permission_mode is auto: bypass disabled via --settings
    assert world.attached == [["run", "--name", name, *["--", "--settings", agents.claude_mode_settings("auto")]]]


def test_launch_copilot_create_and_run(world):
    cli.launch(world.project, ["--continue"], agent="copilot")
    (create,) = world.creates()
    assert create[:2] == ("create", "copilot")
    assert "COPILOT_CUSTOM_INSTRUCTIONS_DIRS=/etc/cs-agent" in create
    name = create[create.index("--name") + 1]
    assert config.sandbox_record(name)["agent"] == "copilot"
    assert ("copilot", "config", "includeCoAuthoredBy", "false") in world.execs()
    (argv,) = world.attached
    assert argv[:3] == ["run", "--name", name]
    assert "COPILOT_CUSTOM_INSTRUCTIONS_DIRS=/etc/cs-agent" in argv
    sep = argv.index("--")
    assert argv[sep + 1] == "--deny-tool" and argv[-1] == "--continue"
    assert "shell(gh api)" in argv and "write(.env)" in argv


def test_agent_from_config_and_validation(world):
    config.CONFIG_FILE.write_text('agent = "copilot"\n', encoding="utf-8")
    cli.launch(world.project, [], attach=False)
    assert world.creates()[0][1] == "copilot"
    config.CONFIG_FILE.write_text('agent = "bogus"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        cli.launch(world.project, [], attach=False)
    r = runner.invoke(cli.app, ["open", "--agent", "gemini", "--no-scan", "-d", str(world.project)])
    assert r.exit_code != 0


def test_existing_sandbox_keeps_its_agent(world, capsys):
    cli.launch(world.project, [], attach=False, agent="copilot")
    capsys.readouterr()
    cli.launch(world.project, [], agent="claude")
    err = capsys.readouterr().err
    assert "runs GitHub Copilot" in err and "cs rebuild --agent claude" in err
    assert len(world.creates()) == 1
    assert "--deny-tool" in world.attached[-1]  # still launched as copilot
    cli.launch(world.project, [])  # no flag: no warning
    assert "ignored" not in capsys.readouterr().err


def test_legacy_record_without_agent_is_claude(world):
    cli.launch(world.project, [], attach=False)
    name = world.creates()[0][world.creates()[0].index("--name") + 1]
    raw = json.loads(config.STATE_FILE.read_text())
    del raw["sandboxes"][name]["agent"]
    config.STATE_FILE.write_text(json.dumps(raw))
    assert config.sandbox_record(name)["agent"] == "claude"
    cli.launch(world.project, [])
    assert world.attached[-1] == ["run", "--name", name, *["--", "--settings", agents.claude_mode_settings("auto")]]


def test_rebuild_keeps_or_switches_agent(world, monkeypatch):
    monkeypatch.setattr(cli, "fetch_from_sandbox", lambda name, restart=False: [])
    cli.launch(world.project, [], attach=False, agent="copilot")
    name = next(iter(world.boxes))

    def removed(*args, **kw):
        if args[:1] == ("rm",):
            world.boxes.pop(name, None)
        return World.run(world, *args, **kw)
    monkeypatch.setattr(sbx, "run", removed)
    runner.invoke(cli.app, ["rebuild", str(world.project), "-y"])
    assert world.creates()[-1][1] == "copilot"  # kept
    r = runner.invoke(cli.app, ["rebuild", str(world.project), "-y", "--agent", "claude"])
    assert r.exit_code == 0, r.output
    assert world.creates()[-1][1] == "claude"
    assert config.sandbox_record(name)["agent"] == "claude"


def test_dry_run_prints_the_sbx_command(world, capsys):
    cli.launch(world.project, [], agent="copilot", dry_run=True)
    out = capsys.readouterr().out
    assert out.startswith("sbx run --name ") and "--deny-tool 'shell(gh api)'" in out
    assert not world.attached


def test_registry_deny_failure_aborts_launch(world, monkeypatch):
    def boom(host, name, methods=""):
        raise sbx.SbxError("policy daemon unavailable")
    monkeypatch.setattr(sbx, "deny_methods", boom)
    with pytest.raises(typer.Exit):
        cli.launch(world.project, [])
    assert not world.attached  # the agent was never attached
    with pytest.raises(typer.Exit):
        cli.launch(world.project, [], attach=False)


def test_registry_deny_failure_message_says_how_to_retry(world, monkeypatch, capsys):
    monkeypatch.setattr(sbx, "deny_methods", lambda *a, **k: (_ for _ in ()).throw(sbx.SbxError("nope")))
    with pytest.raises(typer.Exit):
        cli.ensure_registry_denies("claude-x", world.project)
    err = capsys.readouterr().err
    assert "registry-1.docker.io" in err and "nope" in err and "Retry with `cs open" in err


def test_deny_methods_verifies_the_rule(monkeypatch):
    state = {"rules": []}

    def fake_json(*args):
        return {"rules": state["rules"]}
    monkeypatch.setattr(sbx, "run_json", fake_json)
    monkeypatch.setattr(sbx, "run", lambda *a, **k: None)  # "succeeds" but adds nothing
    with pytest.raises(sbx.SbxError, match="not listed"):
        sbx.deny_methods("registry.npmjs.org", "box")
    state["rules"] = [{"decision": "deny", "scope": "sandbox:box", "resources": ["registry.npmjs.org"],
                       "methods": ["POST", "PUT", "PATCH", "DELETE"]}]
    assert sbx.deny_methods("registry.npmjs.org", "box") is False


def test_doctor_agent_login(monkeypatch):
    monkeypatch.setattr(sbx, "secret_names", lambda scope=None: {("global", "anthropic")})
    assert cli.agent_login("claude")[0] is True
    ok, detail = cli.agent_login("copilot")
    assert not ok and "sbx secret set copilot" in detail
    monkeypatch.setattr(sbx, "secret_names", lambda scope=None: {("global", "copilot")})
    assert cli.agent_login("copilot")[0] is True
    ok, detail = cli.agent_login("claude")  # no anthropic secret yet: a note, not a failure
    assert ok is None and "/login" in detail and "sbx secret set anthropic" in detail


def test_kit_has_agent_neutral_instructions():
    kit = config.KIT_DIR
    assert (kit / "AGENTS.md").exists() and not (kit / "CLAUDE.md").exists()
    dockerfile = (kit / "dev-tools.dockerfile").read_text()
    assert "COPY AGENTS.md /etc/claude-code/CLAUDE.md" in dockerfile
    assert "COPY AGENTS.md /etc/cs-agent/AGENTS.md" in dockerfile
    assert not any("--chmod" in l and "/etc/" in l for l in dockerfile.splitlines() if not l.lstrip().startswith("#"))


# ---- branch names, quoting ----------------------------------------------------------------

def test_safe_text_escapes_everything_odd():
    assert cli.safe_text("feature/a-b_c.1") == "feature/a-b_c.1"
    assert cli.safe_text("x\x1b[31m") == "x\\x1b\\x5b31m"
    out = cli.safe_text("a\x1b[2Jb\nc\u202ed\U0001F600$(x)")
    assert "\x1b" not in out and "\n" not in out and "\u202e" not in out and "\U0001F600" not in out
    assert "\\x1b" in out and "\\u202e" in out and "\\U0001f600" in out and "\\x24" in out


def test_shell_quote_posix_and_powershell():
    assert cli.shell_quote("plain-name", windows=False) == "plain-name"
    assert cli.shell_quote("a b'$(rm)", windows=False) == "'a b'\"'\"'$(rm)'"
    assert cli.shell_quote("a b", windows=True) == "'a b'"
    assert cli.shell_quote("it's", windows=True) == "'it''s'"


def test_fetch_prints_escaped_names_and_quoted_suggestion(cfg, monkeypatch, capsys):
    monkeypatch.setattr(sbx, "get", lambda n: sbx.Sandbox(n, "running", []))
    monkeypatch.setattr(cli, "target", lambda arg: ("box", None))
    monkeypatch.setattr(cli, "fetch_from_sandbox", lambda n, restart=False: ["sandbox-box/evil\x1b]0;x\x07$(id)"])
    cli.fetch("box")
    cap = capsys.readouterr()
    assert "\x1b" not in cap.out + cap.err and "\x07" not in cap.out + cap.err
    assert "$(id)" not in cap.out and "$(id)" not in cap.err  # escaped, so no live command text
    monkeypatch.setattr(cli, "fetch_from_sandbox", lambda n, restart=False: ["sandbox-box/topic/x"])
    cli.fetch("box")
    assert "git switch -c topic/x sandbox-box/topic/x" in capsys.readouterr().err


def test_target_prefers_sandbox_over_directory_only_for_plain_names(cfg, tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    (proj / "box").mkdir()  # a directory with the same name as a sandbox
    monkeypatch.chdir(proj)
    monkeypatch.setattr(sbx, "get", lambda n: sbx.Sandbox(n, "running", []) if n == "box" else None)
    monkeypatch.setattr(sbx, "list_sandboxes", lambda: [])
    assert cli.target("box") == ("box", None)          # plain name: the sandbox wins
    name, path = cli.target("./box")                    # explicit path: the directory
    assert path == proj.resolve() and name != "box"  # the directory (resolved to its repo root)
    assert cli.target(".")[1] == proj.resolve()
    with pytest.raises(typer.Exit):
        cli.target("nothing-here")


# ---- removal order -----------------------------------------------------------------------

def test_remove_stops_then_restarts_without_session_then_fetches_then_removes(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("CS_CACHE_DIR", str(tmp_path / "cache"))
    proj = tmp_path / "proj"
    proj.mkdir()
    copy = config.repos_dir() / "proj-1"
    (copy / ".git").mkdir(parents=True)
    config.record_sandbox("claude-proj", proj, "clone", copy)
    order = []
    monkeypatch.setattr(sbx, "run", lambda *a, **k: order.append(a[:3]) or subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(repocopy, "fetch_sandbox", lambda p, c, n: order.append(("fetch",)) or ["sandbox-x/main"])
    cli._remove("claude-proj", force=False)
    assert order == [("stop", "claude-proj"), ("exec", "claude-proj", "true"), ("fetch",),
                     ("rm", "-f", "claude-proj")]
    assert not copy.exists() and config.sandbox_record("claude-proj") is None


def test_remove_aborts_when_fetch_fails(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("CS_CACHE_DIR", str(tmp_path / "cache"))
    proj = tmp_path / "proj"
    proj.mkdir()
    copy = config.repos_dir() / "proj-1"
    (copy / ".git").mkdir(parents=True)
    config.record_sandbox("claude-proj", proj, "clone", copy)
    calls = []
    monkeypatch.setattr(sbx, "run", lambda *a, **k: calls.append(a[0]) or subprocess.CompletedProcess(a, 0, "", ""))

    def bad(*a):
        raise repocopy.CopyError("disk full")
    monkeypatch.setattr(repocopy, "fetch_sandbox", bad)
    with pytest.raises(typer.Exit):
        cli._remove("claude-proj", force=False)
    assert "rm" not in calls and copy.exists()


# ---- executables, env.json ----------------------------------------------------------------

def test_sbx_cmd_shim_refused_on_windows():
    with pytest.raises(sbx.SbxError, match="cmd.exe"):
        sbx.check_executable(r"C:\tools\sbx.cmd", windows=True)
    with pytest.raises(sbx.SbxError):
        sbx.check_executable(r"C:\tools\SBX.BAT", windows=True)
    assert sbx.check_executable(r"C:\tools\sbx.exe", windows=True)
    assert sbx.check_executable("/usr/bin/sbx.cmd", windows=False)  # irrelevant off Windows


def test_exe_search_ignores_cwd_and_relative_entries(tmp_path, monkeypatch):
    bindir, cwd = tmp_path / "bin", tmp_path / "work"
    bindir.mkdir()
    cwd.mkdir()
    name = "fake-tool.exe" if os.name == "nt" else "fake-tool"  # Windows only finds PATHEXT names
    for d in (bindir, cwd):
        f = d / name
        f.write_text("#!/bin/sh\n", encoding="utf-8")
        f.chmod(0o755)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(cwd), "relative/dir", str(bindir)]))
    exe.reset()
    found = exe.find("fake-tool")
    assert found and Path(found).resolve() == (bindir / name).resolve()
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(cwd)]))
    exe.reset()
    assert exe.find("fake-tool") is None
    exe.reset()


def test_corrupt_env_json_is_refused(cfg, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    secrets.write_env(proj, {"A": "1"})
    secrets.write_env(proj, {"A": "1", "B": "2"})
    assert json.loads(secrets.env_json(proj).with_name(secrets.env_json(proj).name + ".bak").read_text()) == {"A": "1"}
    secrets.env_json(proj).write_text("{ broken", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="corrupt.*fix the file"):
        secrets.read_env(proj)
    assert secrets.env_json(proj).read_text() == "{ broken"
    if os.name != "nt":
        assert secrets.env_json(proj).stat().st_mode & 0o777 == 0o600


def test_broker_hosts_are_exact_hostnames(monkeypatch):
    answers = iter(["10.0.0.0/16", "*.example.com", "1.2.3.4", "api.example.com:443", "Api.Stripe.com, files.stripe.com"])
    monkeypatch.setattr(typer, "prompt", lambda *a, **k: next(answers))
    assert cli._ask_hosts("KEY") == ["api.stripe.com", "files.stripe.com"]


def test_domain_add_private_flag(cfg, tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    monkeypatch.setattr(sbx, "list_sandboxes", lambda: [])
    r = runner.invoke(cli.app, ["domain", "add", "192.168.1.5", "-p", str(proj)])
    assert r.exit_code != 0 and "--private" in r.output
    r = runner.invoke(cli.app, ["domain", "add", "192.168.1.5", "--private", "-p", str(proj)])
    assert r.exit_code == 0, r.output
    assert config.read_domains(config.project_file(proj)) == ["192.168.1.5"]


# ---- Claude permission mode -------------------------------------------------------


def test_claude_mode_settings_disable_bypass_and_set_mode():
    s = json.loads(agents.claude_mode_settings("acceptEdits"))
    assert s == {"permissions": {"disableBypassPermissionsMode": "disable", "defaultMode": "acceptEdits"}}


def test_agent_args_per_claude_mode():
    args = agents.agent_args("claude", ["--continue"], claude_mode="acceptEdits")
    assert args[0] == "--settings" and args[-1] == "--continue"  # first arg starts with '-' (sbx contract)
    assert agents.agent_args("claude", ["--continue"], claude_mode="bypassPermissions") == ["--continue"]
    assert "--settings" not in agents.agent_args("copilot", [], claude_mode="acceptEdits")


def test_claude_permission_mode_config(cfg):
    from claude_sandbox import config
    assert config.claude_permission_mode() == "auto"  # default, also when the key is missing
    config.CONFIG_FILE.write_text('claude_permission_mode = "plan"\n', encoding="utf-8")
    assert config.claude_permission_mode() == "plan"
    assert config.claude_permission_mode("bypassPermissions") == "bypassPermissions"
    assert config.claude_permission_mode("manual") == "manual"
    with pytest.raises(config.ConfigError):
        config.claude_permission_mode("yolo")
    config.CONFIG_FILE.write_text('claude_permission_mode = "nope"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.claude_permission_mode()


def test_bypass_mode_with_bare_prompt_keeps_the_bypass_flag():
    assert agents.agent_args("claude", ["fix the bug"], claude_mode="bypassPermissions") == \
        ["--dangerously-skip-permissions", "fix the bug"]
    assert agents.agent_args("claude", ["--continue"], claude_mode="bypassPermissions") == ["--continue"]
    assert agents.agent_args("claude", [], claude_mode="bypassPermissions") == []
    args = agents.agent_args("claude", ["fix the bug"], claude_mode="auto")
    assert args[0] == "--settings" and args[-1] == "fix the bug"


def test_launch_passes_permission_mode_to_sbx_run(world):
    cli.launch(world.project, [], permission_mode="plan")
    name = world.creates()[-1][world.creates()[-1].index("--name") + 1]
    assert world.attached[-1] == ["run", "--name", name, "--", "--settings", agents.claude_mode_settings("plan")]


def test_bad_permission_mode_fails_before_creating(world):
    with pytest.raises(config.ConfigError):
        cli.launch(world.project, [], permission_mode="yolo")
    assert not world.creates()
