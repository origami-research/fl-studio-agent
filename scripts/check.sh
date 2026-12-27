#!/usr/bin/env bash
# The whole fast suite and ruff, in balanced shards at once (--shard, tests/conftest.py).
#   scripts/check.sh           the checkout you are in, on this computer
#   SHARDS=8 scripts/check.sh  choose the number of shards
# Prints the failures, one result line per shard and the total. Exits non-zero if anything failed.
set -uo pipefail
root="$(git rev-parse --show-toplevel)" || exit 2
work="$(mktemp -d "${TMPDIR:-/tmp}/fl-check.XXXXXXXX")"
trap 'rm -rf "$work"' EXIT
started=$SECONDS

cd "$root/mcp-server" || exit 2
shards="${SHARDS:-4}"
export PYTHONDONTWRITEBYTECODE=1
failed=0
pids=()
for i in $(seq "$shards"); do
    uv run --no-sync python -m pytest -q --shard "$i/$shards" -p no:cacheprovider --durations=5 >"$work/$i.txt" 2>&1 &
    pids+=($!)
done
uvx ruff check .. >"$work/ruff.txt" 2>&1 || { failed=1; cat "$work/ruff.txt"; }
for pid in "${pids[@]}"; do wait "$pid" || failed=1; done
grep -hE '^(FAILED|ERROR)' "$work"/[0-9]*.txt | cut -c1-240
for i in $(seq "$shards"); do echo "$i/$shards: $(tail -n 1 "$work/$i.txt")"; done
count() { grep -hE '^[0-9]+ .* in [0-9.]+s' "$work"/[0-9]*.txt | grep -oE "[0-9]+ $1" | awk '{ n += $1 } END { print n + 0 }'; }
echo "pytest: $(count passed) passed, $(count skipped) skipped, $(count failed) failed"
echo "slowest:"
grep -hE '^[0-9.]+s (call|setup)' "$work"/[0-9]*.txt | sort -rn | head -n 5
echo "$([ "$failed" = 0 ] && echo PASS || echo FAIL) in $((SECONDS - started)) s"
exit "$failed"
