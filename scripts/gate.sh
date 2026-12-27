#!/usr/bin/env bash
# Gate a remote PR head or branch from a disposable, clean checkout.
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: scripts/gate.sh [PR_NUMBER|BRANCH|HEAD]

Gates a fresh checkout of origin's PR head, branch, or default HEAD. The
checkout is removed when the gate finishes. With no argument, HEAD means the
remote default branch.
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
    usage
    exit 0
fi

if [ "$#" -gt 1 ]; then
    usage >&2
    exit 2
fi

source_root="$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." rev-parse --show-toplevel)"
origin_url="$(git -C "$source_root" remote get-url origin)"
target="${1:-HEAD}"
checkout_root="$(mktemp -d "${TMPDIR:-/tmp}/fl-mcp-gate.XXXXXXXX")"
checkout="$checkout_root/repo"
pytest_log="$checkout_root/pytest.log"
head_sha="unknown"
failed=0
pytest_passed="unknown"
pytest_skipped="unknown"

# shellcheck disable=SC2329 # Invoked by the EXIT trap below.
cleanup() {
    rm -rf "$checkout_root"
}

summary() {
    local result="PASS"
    if [ "$failed" -ne 0 ]; then
        result="FAIL"
    fi
    printf '\n%s: head=%s pytest=%s passed, %s skipped\n' "$result" "$head_sha" "$pytest_passed" "$pytest_skipped"
}

trap cleanup EXIT
trap 'failed=1; summary; exit 1' ERR
trap 'failed=1; summary; exit 1' INT TERM

run_phase() {
    local name="$1"
    shift
    printf '\n==> %s\n' "$name"
    if "$@"; then
        printf '    PASS: %s\n' "$name"
    else
        printf '    FAIL: %s\n' "$name" >&2
        failed=1
    fi
}

printf 'Fresh checkout: %s\n' "$target"
git clone --quiet --no-checkout "$origin_url" "$checkout"

if [[ "$target" =~ ^[0-9]+$ ]]; then
    git -C "$checkout" fetch --quiet --no-tags origin "refs/pull/$target/head:refs/remotes/origin/pr/$target"
    gate_ref="refs/remotes/origin/pr/$target"
elif [ "$target" = "HEAD" ]; then
    gate_ref="origin/HEAD"
else
    git -C "$checkout" fetch --quiet --no-tags origin "refs/heads/$target:refs/remotes/origin/$target"
    gate_ref="refs/remotes/origin/$target"
fi

git -C "$checkout" checkout --quiet --detach "$gate_ref"
head_sha="$(git -C "$checkout" rev-parse HEAD)"
printf 'Gating head: %s\n' "$head_sha"

cd "$checkout/mcp-server"
run_phase "uv sync" uv sync --locked --python 3.12
run_phase "editable root install (harness)" uv pip install --python .venv/bin/python -e ..

cd "$checkout"
run_phase "publication rehearsal" bash scripts/oss/test-publish.sh
run_phase "native SDK fetch" ./native/scripts/fetch_sdk.sh
if [ "$failed" -eq 0 ]; then
    run_phase "native configure" cmake -S native -B native/build
    run_phase "native build" cmake --build native/build
    run_phase "native tests" ctest --test-dir native/build
fi

# This script's own copy, so a branch from before scripts/check.sh is gated the same way.
printf '\n==> pytest and ruff\n'
if bash "$source_root/scripts/check.sh" 2>&1 | tee "$pytest_log"; then
    printf '    PASS: pytest and ruff\n'
else
    printf '    FAIL: pytest and ruff\n' >&2
    failed=1
fi
pytest_passed="$(sed -nE 's/^pytest: ([0-9]+) passed.*/\1/p' "$pytest_log")"
pytest_skipped="$(sed -nE 's/^pytest: .* ([0-9]+) skipped.*/\1/p' "$pytest_log")"
summary
exit "$failed"
