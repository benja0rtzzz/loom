#!/usr/bin/env bash
# pr-open.sh — the one door for a goal's work to reach its branch (one commit a unit, then one for the goal) and for its PR to open. Raw
# `gh pr create` is denied by scripts/tracker-guard.sh. A wrapper: every decision lives in scripts/pr_open.py, which tests/test_pr_open.py
# calls in-process; tests/test_pr_doors.py runs this as a process. `GH` and `DANGER_BIN` name the gh binary and danger.py's stand-in.
set -euo pipefail
unset CDPATH  # it makes `cd` print its target, corrupting $(cd … && pwd) when the script is invoked by a relative path

HERE="$(cd "$(dirname "$0")" && pwd)"
exec uv run --offline --no-project --python '>=3.11' python "$HERE/pr_open.py" "$@"
