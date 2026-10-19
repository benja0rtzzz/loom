#!/usr/bin/env bash
# pr-open.sh — the one door for a goal's work to reach its branch: one staged change becomes exactly one commit on the goal's
# branch on origin (no PR), and the goal's PR opens once, with --open. Raw `gh pr create` is denied by scripts/tracker-guard.sh,
# so this is the only path. Run a unit from inside its worktree. This is a wrapper: every decision (the arguments and their
# refusals, the unit's commit and its place on the branch, the verdict, the generated PR body, nothing per unit, the amend rules) lives in
# scripts/pr_open.py, which tests/test_pr_open.py calls in-process; tests/test_pr_doors.py runs this wrapper as a process
# (the part only a process shows). `GH` (default `gh`) is the gh binary and `DANGER_BIN` (default: scripts/danger.py through
# uv) the one that reads the unit's diff — tests substitute stubs. Python runs the way the doors run scripts/danger.py: uv, stdlib only.
set -euo pipefail
# CDPATH makes `cd` print its target, corrupting $(cd … && pwd) captures when the script is invoked via a relative
# path — neutralize it.
unset CDPATH

HERE="$(cd "$(dirname "$0")" && pwd)"
exec uv run --offline --no-project --python '>=3.11' python "$HERE/pr_open.py" "$@"
