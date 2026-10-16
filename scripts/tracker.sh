#!/usr/bin/env bash
# tracker.sh — the one door to the tracker: a wrapper that runs scripts/tracker.py, where the tracker
# contract, the caps and the verbs live (that file's head states the contract; this script with no
# arguments prints the usage). Raw tracker writes are denied by scripts/tracker-guard.sh (deny list +
# PreToolUse hook, so compound commands and `gh api -f` are covered too), which lets exactly this path
# through: same layering the commit gate uses (bare `git commit` denied, pr-open.sh allowed). The `gh`
# calls tracker.py makes run inside that process, invisible to the guard: it inspects the agent's command
# string. `GH` (default `gh`) is the gh binary: tests substitute a stub.
#
# The decisions are Python functions the tests call in process; this wrapper is only the path and the
# interpreter (stdlib only, run the way the other doors run scripts/danger.py).
set -euo pipefail
# CDPATH makes `cd` print its target, corrupting $(cd … && pwd) captures when the script is invoked via a
# relative path — neutralize it.
unset CDPATH

HERE="$(cd "$(dirname "$0")" && pwd)"
exec uv run --offline --no-project --python '>=3.11' python "$HERE/tracker.py" "$@"
