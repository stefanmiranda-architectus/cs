#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

# Install pipx applications system-wide
export PIPX_HOME=/opt/pipx
export PIPX_BIN_DIR=/usr/local/bin

# --------------------------------------------------
# 1. System dependencies
# --------------------------------------------------

# The sandbox may still be running its own apt-get at startup; wait for the
# lock instead of failing (DPkg::Lock::Timeout waits up to 60s per attempt; 12 attempts).
apt_retry() {
  local i
  for i in $(seq 1 12); do
    "$@" && return 0
    echo "apt busy or failed; retrying in 5s ($i/12)..." >&2
    sleep 5
  done
  return 1
}

apt_retry apt-get -o DPkg::Lock::Timeout=60 update

apt_retry apt-get -o DPkg::Lock::Timeout=60 install -y --no-install-recommends \
  python3 \
  python3-venv \
  python3-pip \
  pipx \
  nodejs \
  npm \
  git \
  curl \
  jq \
  ripgrep \
  fd-find \
  unzip \
  ca-certificates

# --------------------------------------------------
# 2. Python development tools
# --------------------------------------------------

pipx install uv

# --------------------------------------------------
# 3. TypeScript development tools
# --------------------------------------------------

npm install -g typescript
export PATH="$(npm config get prefix)/bin:$PATH"

# --------------------------------------------------
# 4. AWS CLI v2 --------------------------------------------------

case "$(uname -m)" in
  x86_64)
    arch="x86_64"
    ;;
  aarch64)
    arch="aarch64"
    ;;
  *)
    echo "Unsupported architecture: $(uname -m)"
    exit 1
    ;;
esac

curl -fsSL \
  "https://awscli.amazonaws.com/awscli-exe-linux-${arch}.zip" \
  -o /tmp/awscliv2.zip

mkdir -p /tmp/awscli-install

unzip -q /tmp/awscliv2.zip -d /tmp/awscli-install

# --update: this hook runs again whenever sbx recreates the container (e.g. `sbx kit add`).
/tmp/awscli-install/aws/install --update

# --------------------------------------------------
# 5. Azure CLI
# --------------------------------------------------

pipx install azure-cli



# Ensure Claude Code can read its managed policy
install -d -o root -g root -m 0755 \
  /etc/claude-code/managed-settings.d

chown root:root /etc/claude-code/managed-settings.json
chmod 0644 /etc/claude-code/managed-settings.json
chmod 0755 /etc/claude-code



# --------------------------------------------------
# 6. Clean up
# --------------------------------------------------

rm -rf /tmp/awscliv2.zip /tmp/awscli-install

apt-get clean
rm -rf /var/lib/apt/lists/*

# --------------------------------------------------
# 7. Verify installation
# --------------------------------------------------

echo ""
echo "=========================================="
echo " Development tools installed successfully"
echo "=========================================="

python3 --version
node --version
npm --version
git --version
uv --version
tsc --version
aws --version
az version

# This hook runs as root with HOME=/home/agent, so apt/npm/az/etc. leave root-owned
# ~/.cache, ~/.npm, ~/.azure behind. Hand them to the agent user: GitHub Copilot CLI
# (and anything else running as the agent) can't write to ~/.cache otherwise.
if id agent >/dev/null 2>&1 && [ -d /home/agent ]; then
  # (skip .claude/.copilot: their kits own them and parts are read-only mounts)
  find /home/agent -xdev -user root -not -path '/home/agent/.claude*' -not -path '/home/agent/.copilot*' \
    -exec chown -h agent:agent {} + || echo "warning: could not hand all of /home/agent to the agent user" >&2
fi

echo ""
echo "Development environment ready."
