#!/usr/bin/env bash
# Whole fast suite and Ruff. SHARDS=4 runs four interleaved pytest processes.
set -euo pipefail
shards="${SHARDS-1}"
[[ "$shards" =~ ^([1-9]|10)$ ]] || { echo "SHARDS must be an integer from 1 to 10" >&2; exit 2; }
cd "$(dirname "${BASH_SOURCE[0]}")/../mcp-server"
work="$(mktemp -d "${TMPDIR:-/tmp}/fl-check.XXXXXXXX")"
trap 'rm -rf "$work"' EXIT

export PYTHONDONTWRITEBYTECODE=1
for ((i=1; i<=shards; i++)); do
    # Numba can mix one shard's compiled function with another's wrapper and crash.
    NUMBA_CACHE_DIR="$work/$i" uv run --no-sync python -m pytest -q --shard "$i/$shards" \
        -p no:cacheprovider --durations=5 >"$work/$i.log" 2>&1 &
    pids[i]=$!
done

failed=0
uvx ruff check .. || failed=1
passed=0 skipped=0
for i in "${!pids[@]}"; do
    log="$work/$i.log"
    result=0
    wait "${pids[i]}" || result=$?
    last="$(tail -n 1 "$log")"
    echo "$i/$shards: $last"
    if [[ "$last" =~ ^[0-9]+\ .*\ in\ [0-9.]+s ]]; then
        if [[ "$last" =~ ([0-9]+)\ passed ]] && (( BASH_REMATCH[1] > 0 )); then
            passed=$((passed + BASH_REMATCH[1]))
        else
            echo "Shard $i/$shards reported no passing tests" >&2
            result=1
        fi
        if [[ "$last" =~ ([0-9]+)\ skipped ]]; then skipped=$((skipped + BASH_REMATCH[1])); fi
    else
        echo "Shard $i/$shards did not finish" >&2
        result=1
    fi
    if (( result )); then
        failed=1
        grep -E '^(FAILED|ERROR)' "$log" || grep -m 1 -A 25 "Fatal Python error" "$log" || tail -n 15 "$log"
    fi
done
echo "pytest: $passed passed, $skipped skipped"
exit "$failed"
