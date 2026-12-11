#!/bin/sh
# One-command macOS setup for FL Studio Agent:
#   curl -fsSL https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.sh | sh
#
# Ensures uv is installed and runs fl-mcp-install (FL scripts, MIDI assignment,
# checksum-verified Bridge plugin, CC0 sound packs, CLAP + Spleeter models,
# FLMCP Agent.flp, and detected MCP clients: Claude Desktop, Claude Code, Codex,
# Antigravity, OpenCode, Cursor, VS Code, and Windsurf). Safe to rerun; close FL
# Studio first.
set -eu

os="$(uname -s)"
case "$os" in
  Darwin) ;;
  MINGW*|MSYS*|CYGWIN*)
    cat <<'EOF'
Windows detected. Run this command in PowerShell (close FL Studio first):
  irm https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.ps1 | iex
EOF
    exit 0
    ;;
  *)
    printf 'fl-studio-agent requires macOS or Windows (detected: %s).\n' "$os" >&2
    exit 1
    ;;
esac

if ! command -v uvx >/dev/null 2>&1; then
  for dir in "$HOME/.local/bin" "$HOME/.cargo/bin"; do
    if [ -x "$dir/uvx" ]; then
      PATH="$dir:$PATH"
      export PATH
      break
    fi
  done
fi

if ! command -v uvx >/dev/null 2>&1; then
  printf 'Installing uv...\n' >&2
  curl -LsSf https://astral.sh/uv/install.sh | sh
  PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  export PATH
fi

uvx --python 3.12 --from fl-studio-agent@latest fl-mcp-install "$@"
