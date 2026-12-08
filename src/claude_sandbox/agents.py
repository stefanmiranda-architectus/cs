"""The coding agents cs can run in a sandbox, and how each differs.

claude  guardrails: managed-settings.json (Claude Code deny rules, fine-grained patterns)
        instructions: /etc/claude-code/CLAUDE.md (read by Claude Code automatically)
copilot guardrails: `--deny-tool` flags on every `sbx run` (command + first subcommand only)
        instructions: AGENTS.md in a directory named by COPILOT_CUSTOM_INSTRUCTIONS_DIRS
"""

from __future__ import annotations

import json
from pathlib import Path

from . import config

AGENTS = config.AGENTS
LABELS = {"claude": "Claude", "copilot": "GitHub Copilot"}
SERVICES = {"claude": "anthropic", "copilot": "copilot"}  # the `sbx secret set <service>` that logs in

INSTRUCTIONS_DIR = "/etc/cs-agent"
COPILOT_ENV = {"COPILOT_CUSTOM_INSTRUCTIONS_DIRS": INSTRUCTIONS_DIR}

# Equivalent of the deny rules in managed-settings.json, as far as copilot's `--deny-tool`
# can express them (a shell rule matches the command and its first subcommand only, so
# `git push --force` / `gh pr merge` can't be singled out: protect the default branch on GitHub).
COPILOT_DENY_TOOLS = (
    "shell(terraform plan)",
    "shell(terraform apply)",
    "shell(terraform destroy)",
    "shell(gh secret)",
    "shell(gh release)",
    "shell(gh api)",
    "shell(gh auth)",
    "shell(env)",
    "shell(printenv)",
    "write(.env)",
    "write(.env.*)",
    # reads of credential files (Claude: Read(**/.env), Read(**/*.pem), Read(~/.ssh/**) ...)
    "read(.env)",
    "read(.env.*)",
    "read(*.pem)",
    "read(*.key)",
    "read(*.tfstate)",
    "read(secrets/**)",
    "read(~/.aws/**)",
    "read(~/.azure/**)",
    "read(~/.ssh/**)",
)


def label(agent: str) -> str:
    return LABELS.get(agent, agent)


def create_args(agent: str, name: str, kit: Path, target: list[str],
                extra_kits: list[Path] | None = None) -> list[str]:
    """`sbx create` arguments; `target` is the workspace part (e.g. ['--clone', copy] or [project]);
    `extra_kits` are the project's `cs tools` kits, added after the dev-tools kit."""
    args = ["create", agent, "--kit", str(kit)]
    for k in extra_kits or []:
        args += ["--kit", str(k)]
    args += ["--name", name]
    if agent == "copilot":
        for k, v in COPILOT_ENV.items():
            args += ["--env", f"{k}={v}"]
    return args + target


def run_flags(agent: str) -> list[str]:
    """Extra `sbx run` flags (before `--`)."""
    args: list[str] = []
    if agent == "copilot":
        for k, v in COPILOT_ENV.items():
            args += ["--env", f"{k}={v}"]
    return args


def claude_mode_settings(mode: str) -> str:
    """--settings JSON that starts Claude in `mode`. sbx always launches Claude with
    --dangerously-skip-permissions, which beats --permission-mode, so bypass has to be
    disabled for any other mode to take effect (verified with Claude Code 2.1.x)."""
    return json.dumps({"permissions": {"disableBypassPermissionsMode": "disable", "defaultMode": mode}},
                      separators=(",", ":"))


def agent_args(agent: str, user_args: list[str], claude_mode: str = "bypassPermissions") -> list[str]:
    """Arguments after `--` for the agent itself. For copilot the deny rules come first: sbx
    only appends them to `copilot --yolo` when the first one starts with '-'."""
    args: list[str] = []
    if agent == "claude" and claude_mode != "bypassPermissions":
        args += ["--settings", claude_mode_settings(claude_mode)]
    elif agent == "claude" and user_args and not user_args[0].startswith("-"):
        # sbx only adds --dangerously-skip-permissions when the first arg starts with '-'
        # (or there are none); a bare prompt would otherwise start Claude without it.
        args += ["--dangerously-skip-permissions"]
    if agent == "copilot":
        for rule in COPILOT_DENY_TOOLS:
            args += ["--deny-tool", rule]
    return args + list(user_args)


def post_create_commands(agent: str) -> list[list[str]]:
    """Commands to run inside a new sandbox via `sbx exec <name> ...`."""
    if agent == "copilot":
        return [["copilot", "config", "includeCoAuthoredBy", "false"]]
    return []
