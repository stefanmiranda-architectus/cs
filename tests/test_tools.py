import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from claude_sandbox import agents, cli, config, sbx, tools

runner = CliRunner()


@pytest.fixture
def project(tmp_path, monkeypatch, cfg):
    p = tmp_path / "proj"
    p.mkdir()
    monkeypatch.chdir(p)
    monkeypatch.setattr(sbx, "name_for", lambda path: "claude-proj")
    return p.resolve()


@pytest.fixture
def fake_sbx(monkeypatch):
    """Records sbx.run calls; `box` is the sandbox (None = none), `kits` what it has."""
    st = {"box": None, "kits": [], "calls": [], "validate_rc": 0}
    monkeypatch.setattr(sbx, "get", lambda n: st["box"])
    monkeypatch.setattr(sbx, "kits", lambda n: list(st["kits"]))
    monkeypatch.setattr(cli, "mode_of", lambda n: "clone")

    def run(*a, **k):
        st["calls"].append(a)
        rc = st["validate_rc"] if a[:2] == ("kit", "validate") else 0
        return subprocess.CompletedProcess(a, rc, "", "bad kit" if rc else "")

    monkeypatch.setattr(sbx, "run", run)
    return st


def box(st, kits=()):
    st["box"] = sbx.Sandbox("claude-proj", "running", ["/copy"])
    st["kits"] = list(kits)


def kit_calls(st, verb):
    if verb == "stop":
        return [c for c in st["calls"] if c[0] == "stop"]
    return [c for c in st["calls"] if c[:2] == ("kit", verb)]


def test_parse_apt_names():
    assert tools.parse("apt:graphviz") == "apt:graphviz"
    assert tools.parse("apt:g++") == "apt:g++"
    assert tools.parse("apt:libstdc++6.1-dev") == "apt:libstdc++6.1-dev"
    for bad in ["apt:", "apt:-x", "apt:Graphviz", "apt:a b", "apt:a;b", "apt:$(id)", "apt:a|b", "apt:a&b",
                "apt:a'b", 'apt:a"b', "apt:a\nb", "apt:" + "a" * 101, "apt:.x", "apt:a/b", "apt:foo."]:
        with pytest.raises(tools.ToolsError):
            tools.parse(bad)


def test_parse_stack_and_dir(tmp_path):
    assert tools.parse("dotnet") == "dotnet"
    with pytest.raises(tools.ToolsError, match="unknown stack.*apt:nope"):
        tools.parse("nope")
    with pytest.raises(tools.ToolsError, match="not a directory"):
        tools.parse(str(tmp_path / "missing"))
    kit = tmp_path / "our-kit"
    kit.mkdir()
    assert tools.parse(str(kit)) == str(kit.resolve())
    assert Path(tools.parse(str(kit))).is_absolute()


def test_stacks_lists_dotnet():
    assert ".NET" in tools.stacks()["dotnet"]


def test_read_write_roundtrip(project):
    assert tools.read(project) == []
    tools.write(project, ["dotnet", "apt:jq", str(project)])
    f = tools.tools_file(project)
    assert f.read_text().startswith("# ")
    f.write_text(f.read_text() + "dotnet\nBad Line\napt:-x\nrelative/dir\n")
    assert tools.read(project) == ["dotnet", "apt:jq", str(project)]
    f.write_bytes(b"\xff\xfe")
    with pytest.raises(tools.ToolsError, match="fix or delete"):
        tools.read(project)
    assert cli.read_tools(project) == []


def test_apt_kit_generation(cfg):
    d = tools.kit_dir("apt:graphviz")
    assert d == config.CONFIG_DIR / "kits" / "apt-graphviz"
    text = (d / "spec.yaml").read_text()
    assert "kind: mixin" in text and "install -y --no-install-recommends graphviz" in text
    assert "deb.debian.org" in text and "runtime" not in text.replace("no runtime", "")
    assert text.startswith("# syntax=docker/sandbox-kit:3") and 'schemaVersion: "3"' in text
    mtime = (d / "spec.yaml").stat().st_mtime_ns
    assert tools.kit_dir("apt:graphviz") == d and (d / "spec.yaml").read_text() == text  # deterministic
    assert (d / "spec.yaml").stat().st_mtime_ns == mtime  # not rewritten
    assert tools.apt_spec("graphviz") == text


def test_kit_dir_stack_and_custom(tmp_path):
    assert (tools.kit_dir("dotnet") / "spec.yaml").is_file()
    with pytest.raises(tools.ToolsError):
        tools.kit_dir("nope")
    with pytest.raises(tools.ToolsError):
        tools.kit_dir(str(tmp_path / "gone"))


def test_applied_matches_by_identity(cfg):
    apt = str(tools.apt_kits_dir())
    other = "/opt/venv/lib/python3.12/site-packages/claude_sandbox/kit/stacks/dotnet"
    assert tools.applied(["/x/kit/dev-tools", other], "dotnet")
    assert tools.applied(["C:\\Users\\a\\claude_sandbox\\kit\\stacks\\dotnet"], "dotnet")
    assert not tools.applied(["/x/kit/stacks/dotnet2", "/x/kit/dev-tools"], "dotnet")
    assert tools.applied([f"{apt}/apt-jq"], "apt:jq")
    assert not tools.applied([f"{apt}/apt-jq2"], "apt:jq")
    assert not tools.applied(["/elsewhere/kits/apt-jq"], "apt:jq")  # not cs's generated-kit dir
    assert tools.applied(["/team/our-kit/"], "/team/our-kit")
    assert not tools.applied(["/other/our-kit"], "/team/our-kit")
    assert tools.entry_of(other) == "dotnet" and tools.entry_of(f"{apt}/apt-jq") == "apt:jq"
    assert tools.entry_of("/x/kit/dev-tools") is None


def test_create_args_with_extra_kits():
    a = agents.create_args("claude", "n", Path("/kit"), ["--clone", "/copy"], [Path("/a"), Path("/b")])
    assert a == ["create", "claude", "--kit", "/kit", "--kit", "/a", "--kit", "/b", "--name", "n",
                 "--clone", "/copy"]


def test_create_passes_tools_to_sbx(project, fake_sbx, monkeypatch):
    tools.write(project, ["dotnet", "apt:jq", "nope"])
    monkeypatch.setattr(cli, "setup_sandbox_git", lambda n, p: None)
    monkeypatch.setattr(cli, "warn_remote_credentials", lambda p: None)
    monkeypatch.setattr(cli.repocopy, "sync", lambda p: Path("/copy"))
    warnings = []
    monkeypatch.setattr(cli, "warn", warnings.append)
    cli.create("claude-proj", project, False, "claude")
    create = next(c for c in fake_sbx["calls"] if c[0] == "create")
    kits = [create[i + 1] for i, a in enumerate(create) if a == "--kit"]
    assert kits[0] == str(config.KIT_DIR)
    assert kits[1].replace("\\", "/").endswith("stacks/dotnet")
    assert kits[2].endswith("apt-jq") and len(kits) == 3
    assert any("nope" in w for w in warnings)


def test_add_without_sandbox(project, fake_sbx):
    r = runner.invoke(cli.app, ["tools", "add", "dotnet", "apt:jq"])
    assert r.exit_code == 0, r.output
    assert tools.read(project) == ["dotnet", "apt:jq"]
    assert "installed when the sandbox is created" in r.output
    assert not kit_calls(fake_sbx, "add")


def test_add_rejects_bad_input(project, fake_sbx, tmp_path):
    for arg in ["apt:-x", "nope", str(tmp_path / "missing")]:
        r = runner.invoke(cli.app, ["tools", "add", arg])
        assert r.exit_code != 0
    assert tools.read(project) == []


def test_add_custom_kit_validates(project, fake_sbx, tmp_path):
    kit = tmp_path / "ours"
    kit.mkdir()
    fake_sbx["validate_rc"] = 1
    r = runner.invoke(cli.app, ["tools", "add", str(kit)])
    assert r.exit_code != 0 and "not a valid kit" in r.output and tools.read(project) == []
    fake_sbx["validate_rc"] = 0
    r = runner.invoke(cli.app, ["tools", "add", str(kit)])
    assert r.exit_code == 0 and tools.read(project) == [str(kit.resolve())] and "review it like code" in r.output
    assert tools.load(project).pins[str(kit.resolve())] == tools.kit_hash(kit)


def test_add_with_sandbox_non_interactive(project, fake_sbx, monkeypatch):
    box(fake_sbx)
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    r = runner.invoke(cli.app, ["tools", "add", "dotnet"])
    assert r.exit_code == 0 and "cs rebuild" in r.output
    assert tools.read(project) == ["dotnet"]
    assert not kit_calls(fake_sbx, "add") and not kit_calls(fake_sbx, "stop")


def test_add_interactive_runs_kit_add_then_stop(project, fake_sbx, monkeypatch):
    box(fake_sbx, ["/x/kit/dev-tools"])
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = runner.invoke(cli.app, ["tools", "add", "dotnet"], input="y\n")
    assert r.exit_code == 0, r.output
    assert "allows network access (install)" in r.output and "api.nuget.org:443" in r.output
    calls = fake_sbx["calls"]
    adds = [c for c in calls if c[:2] == ("kit", "add")]
    assert len(adds) == 1 and adds[0][2] == "claude-proj" and adds[0][3].replace("\\", "/").endswith("stacks/dotnet")
    assert calls[-1][0] == "stop" and calls[-1][1] == "claude-proj"
    assert "session ends" in r.output


def test_add_interactive_declined(project, fake_sbx, monkeypatch):
    box(fake_sbx)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = runner.invoke(cli.app, ["tools", "add", "dotnet"], input="\n")  # default is No
    assert r.exit_code == 0 and tools.read(project) == ["dotnet"]
    assert not kit_calls(fake_sbx, "add") and not kit_calls(fake_sbx, "stop")


def test_add_already_applied_does_nothing(project, fake_sbx, monkeypatch):
    box(fake_sbx, ["/old/place/kit/stacks/dotnet"])
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = runner.invoke(cli.app, ["tools", "add", "dotnet"])
    assert r.exit_code == 0 and "already in" in r.output
    assert not kit_calls(fake_sbx, "add") and not kit_calls(fake_sbx, "stop")


def test_add_kit_add_failure_still_stops_and_names_tools(project, fake_sbx, monkeypatch):
    box(fake_sbx)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    orig = sbx.run

    def run(*a, **k):
        if a[:2] == ("kit", "add") and "apt-jq" in a[3]:
            fake_sbx["calls"].append(a)
            return subprocess.CompletedProcess(a, 1, "", "")
        return orig(*a, **k)

    monkeypatch.setattr(sbx, "run", run)
    r = runner.invoke(cli.app, ["tools", "add", "-y", "dotnet", "apt:jq"])
    assert r.exit_code == 0, r.output
    assert len(kit_calls(fake_sbx, "stop")) == 1  # stopped although one kit add failed
    assert "Added dotnet" in r.output and "not added to claude-proj: apt:jq" in r.output


def test_add_unknown_status_does_not_touch_sandbox(project, fake_sbx, monkeypatch):
    box(fake_sbx)
    monkeypatch.setattr(cli, "_interactive", lambda: True)

    def boom(n):
        raise sbx.SbxError("no kits listed")

    monkeypatch.setattr(sbx, "kits", boom)
    r = runner.invoke(cli.app, ["tools", "add", "-y", "dotnet"])
    assert r.exit_code == 0 and "Couldn't tell" in r.output and "cs rebuild" in r.output
    assert not kit_calls(fake_sbx, "add") and not kit_calls(fake_sbx, "stop")


def test_sbx_kits_parsing(monkeypatch):
    def out(text):
        monkeypatch.setattr(sbx, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, text, ""))

    out('{"kits": ["/a", "/b"]}')
    assert sbx.kits("n") == ["/a", "/b"]
    out('{"kits": []}')
    assert sbx.kits("n") == []
    for bad in ['{"name": "n"}', '{"kits": "x"}', '{"kits": null}', "[]", "not json"]:
        out(bad)
        with pytest.raises(sbx.SbxError):
            sbx.kits("n")


def make_kit(d, text="a"):
    d.mkdir(exist_ok=True)
    (d / "spec.yaml").write_text(text)
    return d


def test_kit_hash_changes_with_content_and_names(tmp_path):
    k = make_kit(tmp_path / "k")
    h = tools.kit_hash(k)
    assert h == tools.kit_hash(k) and len(h) == 64
    (k / "x.sh").write_text("1")
    h2 = tools.kit_hash(k)
    assert h2 != h
    (k / "x.sh").write_text("2")
    assert tools.kit_hash(k) != h2


def test_custom_kit_pin_mismatch_is_skipped(project, fake_sbx, tmp_path, monkeypatch):
    kit = make_kit(tmp_path / "ours")
    r = runner.invoke(cli.app, ["tools", "add", str(kit)])
    assert r.exit_code == 0, r.output
    entry = str(kit.resolve())
    assert [e for e, _ in cli.tool_kits(project)] == [entry]
    (kit / "spec.yaml").write_text("changed")
    warnings, real_warn = [], cli.warn
    monkeypatch.setattr(cli, "warn", warnings.append)
    assert cli.tool_kits(project) == []
    assert any("changed since you added it" in w and "cs tools add" in w for w in warnings)
    # re-adding records the new checksum
    monkeypatch.setattr(cli, "warn", real_warn)
    r = runner.invoke(cli.app, ["tools", "add", str(kit)])
    assert "Updated the recorded checksum" in r.output
    assert [e for e, _ in cli.tool_kits(project)] == [entry]


def test_unpinned_old_line_must_be_readded(project, tmp_path, monkeypatch):
    kit = make_kit(tmp_path / "ours")
    tools.tools_file(project).write_text(f"{kit.resolve()}\n")
    warnings = []
    monkeypatch.setattr(cli, "warn", warnings.append)
    assert cli.tool_kits(project) == []
    assert any("no recorded checksum" in w for w in warnings)


def test_custom_kit_inside_project_refused(project, fake_sbx):
    kit = make_kit(project / "kit")
    r = runner.invoke(cli.app, ["tools", "add", str(kit)])
    assert r.exit_code != 0 and "inside the project" in r.output and tools.read(project) == []


def test_rm_custom_kit_whose_dir_is_gone(project, fake_sbx, tmp_path):
    kit = make_kit(tmp_path / "ours")
    runner.invoke(cli.app, ["tools", "add", str(kit)])
    (kit / "spec.yaml").unlink()
    kit.rmdir()
    r = runner.invoke(cli.app, ["tools", "rm", str(kit)])
    assert r.exit_code == 0 and tools.read(project) == [], r.output
    kit = make_kit(tmp_path / "again")
    runner.invoke(cli.app, ["tools", "add", str(kit)])
    r = runner.invoke(cli.app, ["tools", "rm", "again"])  # unique folder name
    assert r.exit_code == 0 and tools.read(project) == []


def test_malformed_lines_are_reported(project, monkeypatch):
    tools.tools_file(project).write_text("dotnet\nBad Line\n")
    warnings = []
    monkeypatch.setattr(cli, "warn", warnings.append)
    assert cli.read_tools(project) == ["dotnet"]
    assert any("Bad Line" in w for w in warnings)


def test_network_hosts():
    hosts = tools.network_hosts(tools.STACKS_DIR / "dotnet")
    assert ("install", "dot.net") in hosts and ("runtime", "api.nuget.org:443") in hosts
    assert all(h != "Install the .NET SDK (LTS)" for _, h in hosts)


def test_network_hosts_of_apt_kit(cfg):
    hosts = tools.network_hosts(tools.kit_dir("apt:jq"))
    assert hosts == [("install", "deb.debian.org"), ("install", "security.debian.org"), ("install", "dhi.io")]


def test_rm(project, fake_sbx):
    tools.write(project, ["dotnet", "apt:jq"])
    r = runner.invoke(cli.app, ["tools", "rm", "apt:jq"])
    assert r.exit_code == 0 and tools.read(project) == ["dotnet"] and "rebuild" not in r.output
    r = runner.invoke(cli.app, ["tools", "rm", "apt:jq"])
    assert r.exit_code != 0 and "isn't in the list" in r.output
    box(fake_sbx, ["/x/kit/stacks/dotnet"])
    r = runner.invoke(cli.app, ["tools", "rm", "dotnet"])
    assert r.exit_code == 0 and tools.read(project) == [] and "cs rebuild" in r.output
    assert "network rules stay" in r.output


def test_ls(project, fake_sbx):
    tools.write(project, ["dotnet", "apt:jq"])
    r = runner.invoke(cli.app, ["tools", "ls"])
    assert r.exit_code == 0
    for text in ["Base tools", "Added to this project", "dotnet  sandbox not created yet",
                 "apt:jq  sandbox not created yet", "Ready-made stacks", "cs tools add dotnet"]:
        assert text in r.output
    box(fake_sbx, ["/x/kit/dev-tools", "/p/kit/stacks/dotnet", str(tools.apt_kits_dir() / "apt-graphviz")])
    r = runner.invoke(cli.app, ["tools", "ls"])
    assert "dotnet  in sandbox" in r.output
    assert "apt:jq  not yet: `cs tools add apt:jq` or `cs rebuild`" in r.output
    assert "apt:graphviz  removed from list but still in sandbox until `cs rebuild`" in r.output


def test_launch_warning_for_pending_tools(project, fake_sbx, monkeypatch):
    warnings = []
    monkeypatch.setattr(cli, "warn", warnings.append)
    cli.warn_pending_tools("claude-proj", project, legacy=False)
    assert fake_sbx["calls"] == [] and warnings == []  # empty list: no sbx call at all
    tools.write(project, ["dotnet", "apt:jq"])
    box(fake_sbx, ["/p/kit/stacks/dotnet"])
    cli.warn_pending_tools("claude-proj", project, legacy=False)
    assert len(warnings) == 1
    assert "apt:jq not in claude-proj yet" in warnings[0] and "cs tools add apt:jq" in warnings[0]
    warnings.clear()
    cli.warn_pending_tools("claude-proj", project, legacy=True)
    assert len(warnings) == 1 and "cs rebuild" in warnings[0]


def test_terraform_stack():
    assert "terraform" in tools.stacks()
    d = tools.kit_dir("terraform")
    hosts = tools.network_hosts(d)
    assert ("install", "releases.hashicorp.com") in hosts and ("runtime", "registry.terraform.io:443") in hosts
    text = (d / "spec.yaml").read_text()
    assert "C874011F0AB405110D02105534365D9472D7468F" in text and "gpgv" in text and "sha256sum -c" in text


def test_apt_kit_fails_fast_on_unknown_package(cfg):
    text = tools.apt_spec("graphviz")
    assert "install -s --no-install-recommends graphviz" in text and "apt cannot install graphviz" in text


def test_debian_has(monkeypatch):
    monkeypatch.setattr(tools, "_madison", lambda p: [{"jq": {"stable": {"1.7": {"architectures": ["source", "amd64"]}}}}])
    assert tools.debian_has("jq") is True
    monkeypatch.setattr(tools, "_madison", lambda p: [{"glibc": {"stable": {"2.41": {"architectures": ["source"]}}}}])
    assert tools.debian_has("glibc") is False  # source package only
    monkeypatch.setattr(tools, "_madison", lambda p: [])
    assert tools.debian_has("terraform") is False
    monkeypatch.setattr(tools, "_madison", lambda p: [{}])
    assert tools.debian_has("terraform") is False

    def offline(p):
        raise OSError("no network")

    monkeypatch.setattr(tools, "_madison", offline)
    assert tools.debian_has("jq") is None
    def garbled(p):
        raise ValueError("not JSON")

    monkeypatch.setattr(tools, "_madison", garbled)
    assert tools.debian_has("jq") is None
    monkeypatch.setattr(tools, "_madison", lambda p: {"error": "x"})
    assert tools.debian_has("jq") is None


def test_add_refuses_package_debian_lacks(project, fake_sbx, monkeypatch):
    monkeypatch.setattr(tools, "debian_has", lambda p: p != "terraform")
    r = runner.invoke(cli.app, ["tools", "add", "apt:jq", "apt:terraform"])
    assert r.exit_code != 0 and "no package named terraform" in r.output
    assert "cs tools add terraform" in r.output and "cs tools rm" not in r.output
    assert tools.read(project) == []
    tools.write(project, ["apt:terraform"])  # added by an older cs
    r = runner.invoke(cli.app, ["tools", "add", "apt:terraform"])
    assert r.exit_code != 0 and "cs tools rm apt:terraform" in r.output


def test_add_apt_when_debian_unreachable(project, fake_sbx, monkeypatch):
    monkeypatch.setattr(tools, "debian_has", lambda p: None)
    r = runner.invoke(cli.app, ["tools", "add", "apt:jq"])
    assert r.exit_code == 0 and "couldn't check" in r.output and tools.read(project) == ["apt:jq"]


def _folded_command(spec: Path) -> str:
    """The `command: >-` of a stack's install hook, folded the way YAML folds it (lines joined by spaces)."""
    lines = spec.read_text().splitlines()
    i = next(n for n, line in enumerate(lines) if line.strip() == "- command: >-")
    body = []
    for line in lines[i + 1:]:
        if line.strip().startswith("description:"):
            break
        body.append(line.strip())
    return " ".join(body)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
def test_terraform_command_is_valid_shell():
    args = shlex.split(_folded_command(tools.STACKS_DIR / "terraform" / "spec.yaml"))
    assert args[:2] == ["sh", "-c"] and len(args) == 3
    r = subprocess.run(["sh", "-n", "-c", args[2]], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
