import pytest

from claude_sandbox import config


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Point cs at a throwaway config directory."""
    d = tmp_path / "cs-config"
    monkeypatch.setattr(config, "CONFIG_DIR", d)
    monkeypatch.setattr(config, "CONFIG_FILE", d / "config.toml")
    monkeypatch.setattr(config, "BASELINE_FILE", d / "baseline-domains.txt")
    monkeypatch.setattr(config, "PROJECTS_DIR", d / "projects")
    monkeypatch.setattr(config, "STATE_FILE", d / "state.json")
    config.ensure()
    return d
