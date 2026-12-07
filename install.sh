#!/bin/sh
# One-command macOS setup for FL Studio Agent:
#   curl -fsSL https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.sh | sh
#
# Ensures uv is installed, runs fl-mcp-install (FL scripts, MIDI assignment,
# checksum-verified Bridge plugin, CC0 sound packs, CLAP + Spleeter models,
# FLMCP Agent.flp, and detected MCP clients: Claude Desktop, Claude Code, Codex,
# Antigravity, OpenCode, Cursor, VS Code, and Windsurf), and prints the two-step launch
# hint. Safe to rerun; close FL Studio first.
set -eu

os="$(uname -s)"
case "$os" in
  Darwin) ;;
  MINGW*|MSYS*|CYGWIN*)
    cat <<'EOF'
Windows detected. Run these two lines in an Administrator PowerShell (with loopMIDI's FLMCP Req and FLMCP Res ports running):
  irm https://astral.sh/uv/install.ps1 | iex
  uvx --python 3.12 --from fl-studio-agent@latest fl-mcp-install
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

json_mode=false
for arg in "$@"; do
  if [ "$arg" = "--json" ]; then
    json_mode=true
  fi
done

if [ "$json_mode" = false ]; then
  printf '\nReady:\n'
  printf '  1. Open FLMCP Agent.flp in FL Studio: open "%s/Documents/Image-Line/FL Studio/Projects/FLMCP Agent.flp"\n' "$HOME"
  printf '  2. Start or restart your MCP client (Claude Desktop, Claude Code, Codex, Antigravity, OpenCode, Cursor, VS Code, or Windsurf) and ask for a track.\n'
fi
