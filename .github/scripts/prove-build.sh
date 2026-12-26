#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../../mcp-server"
exec uv run --no-sync --with z3-solver==5.5.0.0 python ../.github/scripts/prove_build_gate.py
