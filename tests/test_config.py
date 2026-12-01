import os
from pathlib import Path

import pytest

from claude_sandbox import config


@pytest.mark.parametrize("host,expected", [
    ("api.Stripe.com", "api.stripe.com"),
    ("api.example.com.", "api.example.com"),
    ("*.example.com", "*.example.com"),
    ("**.githubusercontent.com", "**.githubusercontent.com"),
    ("db.example.com:5432", "db.example.com:5432"),
    ("10.0.0.0/8", "10.0.0.0/8"),
    ("192.168.1.10:5432", "192.168.1.10:5432"),
])
def test_validate_host_accepts(host, expected):
    assert config.validate_host(host) == expected


@pytest.mark.parametrize("host", ["**", "*", "*.com", "a.com,b.com", "a.com b.com", "-x.com", "foo", "", "a.com\nb.com"])
def test_validate_host_rejects(host):
    with pytest.raises(config.ConfigError):
        config.validate_host(host)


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
