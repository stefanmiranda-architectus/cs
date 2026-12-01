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

/tmp/awscli-install/aws/install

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

echo ""
echo "Development environment ready."
