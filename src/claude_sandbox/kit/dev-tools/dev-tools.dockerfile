# syntax=docker/dockerfile:1
FROM scratch

# Careful with COPY --chmod: BuildKit also applies the mode to parent directories it
# creates. --chmod=0644 into /etc turned /etc into 0644 (no traverse bit) and broke
# DNS, apt and Claude's access to /etc/claude-code for every non-root user.
# 0755 is safe for /usr/local/bin and guarantees the hook is executable even when the
# kit is built from a Windows checkout (no exec bits on the filesystem).
COPY --chmod=0755 install.sh /usr/local/bin/install-dev-tools

# No --chmod on the next three: /etc/claude-code and /etc/cs-agent must stay 0755 and the files
# are readable as-is.
# Claude Code reads /etc/claude-code/CLAUDE.md (and managed-settings.json, which only Claude uses).
COPY managed-settings.json /etc/claude-code/
COPY AGENTS.md /etc/claude-code/CLAUDE.md
# GitHub Copilot CLI loads AGENTS.md from the directories in COPILOT_CUSTOM_INSTRUCTIONS_DIRS,
# which cs sets to /etc/cs-agent. (Not ~/.copilot: a COPY into the agent's home could create
# it with the wrong owner or mode.)
COPY AGENTS.md /etc/cs-agent/AGENTS.md
