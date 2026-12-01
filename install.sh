#!/bin/sh
# Install cs (https://github.com/stefanmiranda-architectus/cs) on Linux or macOS.
#
#   curl -fsSL https://raw.githubusercontent.com/stefanmiranda-architectus/cs/main/install.sh | sh
#
# Installs uv (https://docs.astral.sh/uv/) if it's missing, then installs cs with it into
# ~/.local/bin. uv brings its own Python, so nothing else is needed.
# Env: CS_REF=<branch|tag|commit> to install a specific version (default: main).
#
# Everything is inside main(), called on the last line: a truncated download runs nothing.
set -eu

main() {
  REPO="https://github.com/stefanmiranda-architectus/cs"
  REF="${CS_REF:-main}"
  UV_BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"

  say() { printf '%s\n' "$*"; }
  fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

  command -v git >/dev/null 2>&1 || fail "git is required (cs works on git repositories); install it first"

  # Where uv may live: its installer honours UV_INSTALL_DIR, then XDG_BIN_HOME, then ~/.local/bin.
  find_uv() {
    for d in "${UV_INSTALL_DIR:-}" "${XDG_BIN_HOME:-}" "$HOME/.local/bin"; do
      if [ -n "$d" ] && [ -x "$d/uv" ]; then printf '%s' "$d/uv"; return 0; fi
    done
    return 1
  }

  # Find uv by full path rather than changing PATH first: uv's installer and
  # `uv tool update-shell` only add ~/.local/bin to your shell profile if it isn't on PATH.
  UV="$(command -v uv 2>/dev/null || true)"
  if [ -z "$UV" ]; then UV="$(find_uv || true)"; fi
  if [ -z "$UV" ]; then
    say "Installing uv (used to install and update cs) ..."
    if command -v curl >/dev/null 2>&1; then
      curl -fsSL https://astral.sh/uv/install.sh | sh -s -- --quiet
    elif command -v wget >/dev/null 2>&1; then
      wget -qO- https://astral.sh/uv/install.sh | sh -s -- --quiet
    else
      fail "curl or wget is required"
    fi
    UV="$(find_uv || true)"
    [ -n "$UV" ] || fail "uv was installed but not found in ${UV_INSTALL_DIR:-$UV_BIN_DIR}; open a new terminal and re-run"
  fi

  say "Installing cs from $REPO ($REF) ..."
  "$UV" tool install --quiet --force --python 3.13 "git+$REPO@$REF" </dev/null
  "$UV" tool update-shell --quiet </dev/null >/dev/null 2>&1 || true

  BIN_DIR="$("$UV" tool dir --bin </dev/null 2>/dev/null || printf '%s' "$UV_BIN_DIR")"
  say ""
  say "cs is installed in $BIN_DIR."
  "$BIN_DIR/cs" doctor </dev/null || true
  say ""
  OTHER="$(command -v cs 2>/dev/null || true)"
  if [ -n "$OTHER" ] && [ "$OTHER" != "$BIN_DIR/cs" ]; then
    say "warning: another cs earlier on your PATH ($OTHER) shadows the one just installed ($BIN_DIR/cs)."
    say "         Remove it, or put $BIN_DIR first on your PATH."
  fi
  case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) say "Open a new terminal so 'cs' is on your PATH." ;;
  esac
  say "Next: cd into a git project and run 'cs'. Update later with 'cs self-update'."
}

main "$@"
