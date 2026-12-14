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


@pytest.fixture(autouse=True)
def no_debian_lookup(monkeypatch):
    """Tests never ask Debian's package index; every name counts as found unless a test says otherwise."""
    from claude_sandbox import tools

    def madison(pkg):
        return [{pkg: {"stable": {"1.0-1": {"architectures": ["amd64", "arm64"]}}}}]

    monkeypatch.setattr(tools, "_madison", madison)
