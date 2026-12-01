import json
import os
from pathlib import Path

import pytest

from claude_sandbox import config


@pytest.mark.parametrize("host,expected", [
    ("api.Stripe.com", "api.stripe.com"),
    ("api.example.com.", "api.example.com"),
    ("*.example.com", "*.example.com"),
    ("**.example.co.uk", "**.example.co.uk"),
    ("*.s3.amazonaws.com", "*.s3.amazonaws.com"),
    ("203.0.113.0/24", "203.0.113.0/24"),
    ("2001:db8::/48", "2001:db8::/48"),
    ("host.example.com:65535", "host.example.com:65535"),
    ("db.example.com:5432", "db.example.com:5432"),
    ("203.0.113.10:5432", "203.0.113.10:5432"),
])
def test_validate_host_accepts(host, expected):
    assert config.validate_host(host) == expected


@pytest.mark.parametrize("host", ["**", "*", "*.com", "a.com,b.com", "a.com b.com", "-x.com", "foo", "", "a.com\nb.com"])
def test_validate_host_rejects(host):
    with pytest.raises(config.ConfigError):
        config.validate_host(host)


@pytest.mark.parametrize("host", [
    "0.0.0.0/0", "10.0.0.0/8", "10.0.0.0/15", "::/0", "fd00::/32", "1.2.3.4:0", "1.2.3.4:70000",
    "api.example.com:0", "api.example.com:65536",
    "**.githubusercontent.com", "*.co.uk", "*.com.au", "*.amazonaws.com", "*.github.io", "*.herokuapp.com",
    "*.blob.core.windows.net", "*.ab.io", "**.ac.uk",
])
def test_validate_host_new_rejections(host):
    with pytest.raises(config.ConfigError):
        config.validate_host(host)


def test_read_domains_skips_invalid(cfg, capsys):
    f = cfg / "d.txt"
    f.write_text("# project: x\nok.example.com\n*.com\n0.0.0.0/0  # bad\nok.example.com\n", encoding="utf-8")
    assert config.read_domains(f) == ["ok.example.com"]
    assert "ignoring" in capsys.readouterr().err


def test_comment_paths_cannot_inject_lines(cfg, tmp_path):
    f = config.project_file(tmp_path)
    config.add_domain(f, "a.example.com", project=tmp_path / "x\nevil.example.com")
    assert config.read_domains(f) == ["a.example.com"]


def test_copy_path_keying_and_cache_dir(monkeypatch, tmp_path):
    a, b = tmp_path / "x" / "api", tmp_path / "y" / "api"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    cache = tmp_path / "cache"
    monkeypatch.setenv("CS_CACHE_DIR", str(cache))
    ca, cb = config.copy_path(a), config.copy_path(b)
    assert ca != cb and ca == config.copy_path(a)
    assert ca.parent == cache / "claude-sandbox" / "repos"
    assert ca.name == config.project_file(a).stem and ca.name.startswith("api-")


def test_cache_dir_resolution(monkeypatch, tmp_path):
    monkeypatch.delenv("CS_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    # relative values are ignored
    monkeypatch.setenv("CS_CACHE_DIR", "relative/dir")
    monkeypatch.setenv("XDG_CACHE_HOME", "also/relative")
    assert config._cache_home().is_absolute()
    assert config._cache_home() == Path.home() / ".cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert config._cache_home() == tmp_path / "xdg"
    monkeypatch.setenv("CS_CACHE_DIR", str(tmp_path / "cs"))
    assert config._cache_home() == tmp_path / "cs"
    assert config.cache_dir() == tmp_path / "cs" / "claude-sandbox"


def test_project_file_is_keyed_by_path(tmp_path):
    a, b = tmp_path / "x" / "api", tmp_path / "y" / "api"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    assert config.project_file(a) != config.project_file(b)
    assert config.project_file(a) == config.project_file(a)
    assert config.project_file(a).name.startswith("api-")


def test_domain_file_roundtrip(cfg, tmp_path):
    f = config.project_file(tmp_path)
    assert config.add_domain(f, "api.example.com", project=tmp_path)
    assert not config.add_domain(f, "api.example.com")
    config.add_domain(f, "b.example.com")
    assert config.read_domains(f) == ["api.example.com", "b.example.com"]
    assert f.read_text().startswith("# project:")
    assert config.remove_domain(f, "api.example.com")
    assert not config.remove_domain(f, "api.example.com")
    assert config.read_domains(f) == ["b.example.com"]


def test_relative_xdg_is_ignored(monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/dir")
    assert config._config_home().is_absolute()
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    assert config._config_home().is_absolute()


def test_cs_config_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("CS_CONFIG_DIR", str(tmp_path))
    assert config._config_dir() == tmp_path
    monkeypatch.setenv("CS_CONFIG_DIR", "relative")
    assert config._config_dir() != Path("relative")


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_windows_uses_appdata(monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert config._config_home() == Path(os.environ["APPDATA"])


def test_settings(cfg):
    assert config.setting("scan_on_create", True) is True
    config.CONFIG_FILE.write_text('scan_on_create = false\nworkspace = "~/ws"\n')
    assert config.setting("scan_on_create", True) is False
    assert config.workspace_root() == Path(os.path.expanduser("~/ws"))
    config.CONFIG_FILE.write_text("scan_on_create = 'yes'\n")
    with pytest.raises(config.ConfigError):
        config.setting("scan_on_create", True)
    config.CONFIG_FILE.write_text("not toml [")
    with pytest.raises(config.ConfigError):
        config.workspace_root()


@pytest.mark.parametrize("host", [
    "10.0.0.0/16", "fd00::/48", "192.168.1.10:5432", "127.0.0.1", "127.0.0.0/16", "169.254.169.254",
    "172.16.0.5", "::1", "fe80::1", "192.168.0.0/16", "app.localhost", "printer.local",
])
def test_private_hosts_need_flag(host):
    with pytest.raises(config.ConfigError):
        config.validate_host(host)
    assert config.validate_host(host, allow_private=True)


@pytest.mark.parametrize("host", ["8.8.8.8", "1.2.3.0/24", "*.example.com", "a.example.com:443", "foo", "1.2.3.4",
                                  "::1", "a_b.example.com", "x.example.com/path", "a.b.1"])
def test_exact_hostname_rejects(host):
    with pytest.raises(config.ConfigError):
        config.validate_hostname(host)


def test_exact_hostname_accepts():
    assert config.validate_hostname("API.Stripe.com.") == "api.stripe.com"
    assert config.validate_hostname("a-b.example.co.uk") == "a-b.example.co.uk"


def test_agent_setting(cfg):
    assert config.agent() == "claude"
    config.CONFIG_FILE.write_text('agent = "copilot"\n')
    assert config.agent() == "copilot"
    assert config.agent("claude") == "claude"  # an explicit override wins
    config.CONFIG_FILE.write_text('agent = "gemini"\n')
    with pytest.raises(config.ConfigError):
        config.agent()
    with pytest.raises(config.ConfigError):
        config.agent("gemini")


def test_atomic_write_keeps_backup_and_no_temp_files(tmp_path):
    f = tmp_path / "x.json"
    config.atomic_write(f, "one", backup=True)
    assert not (tmp_path / "x.json.bak").exists()
    config.atomic_write(f, "two", backup=True)
    assert f.read_text() == "two" and (tmp_path / "x.json.bak").read_text() == "one"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.json", "x.json.bak"]


def test_file_lock_excludes_and_is_reentrant(tmp_path):
    lock = tmp_path / "l.lock"
    with config.file_lock(lock):
        with config.file_lock(lock):  # same process: fine
            pass
        assert lock.exists()
        # a different "process" (simulated by clearing the in-process registry) must time out
        held = dict(config._held_locks)
        config._held_locks.clear()
        try:
            with pytest.raises(config.ConfigError):
                with config.file_lock(lock, timeout=0.2):
                    pass
        finally:
            config._held_locks.update(held)
    assert not lock.exists()


def test_file_lock_breaks_stale_lock(tmp_path):
    lock = tmp_path / "l.lock"
    lock.write_text("1\n")
    os.utime(lock, (1, 1))
    with config.file_lock(lock, timeout=1, stale=60):
        pass


def test_corrupt_state_is_refused_not_overwritten(cfg):
    config.STATE_FILE.write_text("{ not json", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="corrupt.*fix the file"):
        config.load_state()
    with pytest.raises(config.ConfigError):
        config.record_sandbox("claude-x", cfg, "mount", None)
    with pytest.raises(config.ConfigError):
        config.forget_sandbox("claude-x")
    assert config.STATE_FILE.read_text(encoding="utf-8") == "{ not json"  # untouched


def test_state_write_is_atomic_with_backup(cfg):
    config.record_sandbox("claude-a", cfg, "mount", None)
    config.record_sandbox("claude-b", cfg, "mount", None)
    bak = config.STATE_FILE.with_name("state.json.bak")
    assert set(json.loads(bak.read_text())["sandboxes"]) == {"claude-a"}
    assert set(config.load_state()["sandboxes"]) == {"claude-a", "claude-b"}
    assert not list(cfg.glob("*.tmp")) and not (cfg / "state.json.lock").exists()


def test_state_records_are_validated(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CS_CACHE_DIR", str(tmp_path / "cache"))
    good_copy = config.repos_dir() / "good-1"
    raw = {"sandboxes": {
        "ok": {"project": "/p", "mode": "clone", "copy": str(good_copy)},
        "new": {"project": "/p2", "mode": "clone", "copy": str(good_copy), "agent": "copilot"},
        "mount": {"project": "/p3", "mode": "mount"},
        "badmode": {"project": "/p", "mode": "weird", "copy": str(good_copy)},
        "nocopy": {"project": "/p", "mode": "clone"},
        "outside": {"project": "/p", "mode": "clone", "copy": str(tmp_path / "elsewhere")},
        "equals-repos": {"project": "/p", "mode": "clone", "copy": str(config.repos_dir())},
        "noproject": {"mode": "clone", "copy": str(good_copy)},
        "badagent": {"project": "/p", "mode": "mount", "agent": "gemini"},
    }, "rules": {}}
    config.STATE_FILE.write_text(json.dumps(raw), encoding="utf-8")
    boxes = config.load_state()["sandboxes"]
    assert set(boxes) == {"ok", "new", "mount", "badagent"}  # the rest: legacy, with a warning
    assert boxes["ok"]["agent"] == "claude"  # records from before agent selection
    assert boxes["new"]["agent"] == "copilot"
    assert boxes["badagent"]["agent"] == "claude"
    assert boxes["mount"]["copy"] == ""
    err = capsys.readouterr().err
    for name in ("badmode", "nocopy", "outside", "equals-repos", "noproject"):
        assert name in err
