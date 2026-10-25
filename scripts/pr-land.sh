#!/usr/bin/env bash
# pr-land.sh — the governor's merge door for a goal's PR: it lands as one squash commit whose message is its description, or is held for the
# maintainer. Raw `gh pr merge` is denied by scripts/tracker-guard.sh. A wrapper: every decision lives in scripts/pr_land.py, which
# tests/test_pr_land.py calls in-process; tests/test_pr_doors.py runs this as a process. `GH`, `UV` (the suite's runner) and `DANGER_BIN` name
# the binaries tests substitute. `--dry-run` is the landing preview.
set -euo pipefail
unset CDPATH  # it makes `cd` print its target, corrupting $(cd … && pwd) when the script is invoked by a relative path

HERE="$(cd "$(dirname "$0")" && pwd)"
export DOOR_UV="${UV:-uv}"  # `uv run` sets UV to itself for what it runs: the suite's runner travels under another name
exec uv run --offline --no-project --python '>=3.11' python "$HERE/pr_land.py" "$@"
