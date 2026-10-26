#!/usr/bin/env bash
# land.sh <issue-number> --outcome "<line>" [--dry-run] — the governor's landing door (ADR 0015): a goal's local branch folds into one
# commit on local main, the suite runs on it first, and nothing is pushed (the maintainer pushes after the demo). A wrapper: every decision
# lives in scripts/land_door.py, which tests/test_land_door.py calls in-process; tests/test_door_wrappers.py runs this as a process. `UV` (the
# suite's runner), `GH` and `DANGER_BIN` name the binaries tests substitute. `--dry-run` runs every check and the suite and moves nothing.
# land.sh <issue-number> --finish — a pushed goal's cleanup: its goal branch, its units' clean worktrees and branches, stale scratch.
set -euo pipefail
unset CDPATH  # it makes `cd` print its target, corrupting $(cd … && pwd) when the script is invoked by a relative path

HERE="$(cd "$(dirname "$0")" && pwd)"
export DOOR_UV="${UV:-uv}"  # `uv run` sets UV to itself for what it runs: the suite's runner travels under another name
exec uv run --offline --no-project --python '>=3.11' python "$HERE/land_door.py" "$@"
