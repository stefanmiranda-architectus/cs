# syntax=docker/dockerfile:1
FROM scratch

# Careful with COPY --chmod: BuildKit also applies the mode to parent directories it
# creates. --chmod=0644 into /etc turned /etc into 0644 (no traverse bit) and broke
# DNS, apt and Claude's access to /etc/claude-code for every non-root user.
# 0755 is safe for /usr/local/bin and guarantees the hook is executable even when the
# kit is built from a Windows checkout (no exec bits on the filesystem).
COPY --chmod=0755 install.sh /usr/local/bin/install-dev-tools

# No --chmod: /etc/claude-code must stay 0755 and these files are readable as-is.
COPY managed-settings.json CLAUDE.md /etc/claude-code/
