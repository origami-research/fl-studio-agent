# Merge gate

Run the local merge gate from any checkout of this repository:

```bash
scripts/gate.sh 170       # GitHub PR number
scripts/gate.sh main      # remote branch
scripts/gate.sh           # origin's default HEAD
```

The script clones `origin` into a disposable directory, resolves and prints the
exact head SHA, then runs the gate there. A PR number is fetched from
`refs/pull/<number>/head`, so the result cannot accidentally use a local or
stale tracking branch.

The gate runs `uv sync --locked --python 3.12`, installs the repository root editable into the
`mcp-server` environment (the tests import `fl_re`). It rehearses publication,
fetches the proprietary SDK, builds and tests native code, then runs the checkout’s `scripts/check.sh`
for the full pytest suite and Ruff. Native work comes first so the Python/C++ differential
test is eligible to run. The SDK fetch, build, tests, Python tests, and Ruff are
all required: any failure exits non-zero. Its final `PASS` or `FAIL` line records
the gated SHA plus pytest passed and skipped counts; compare that SHA with the
PR immediately before merge.

This gate does not open FL Studio. A release needs a second one that does: the live
suite, described in [the launch checklist](oss/launch-checklist.md).

The fetched SDK and build products live only in the disposable checkout and are
removed after the command completes.

From a prepared checkout, `scripts/check.sh` runs just the Python suite and Ruff.
It uses one pytest process by default and accepts up to ten. With enough memory, `SHARDS=4 scripts/check.sh`
runs four interleaved parts in parallel, each with a separate Numba cache. The
same setting applies to the gate. A failed or missing shard fails the check.

## While editing

From a prepared `mcp-server/` checkout, pass the files you need together so
pytest starts once and runs them in sequence. For example, to check the SDK,
decision references, offline folders and suite selection, run

```bash
uv run pytest -qx tests/test_sdk.py tests/test_design_decisions.py tests/test_offline_folders.py tests/test_suite_selection.py
```

`-x` stops at the first failure. A focused run leaves the other tests unverified.
The selection check collects the real end-to-end tests without running them.
Only the full gate above checks a clean remote head. Keep the platform checks
and live release run separate.
