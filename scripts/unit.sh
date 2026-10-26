#!/usr/bin/env bash
# unit.sh — the unit door: a unit's staged change becomes one commit on the goal's local branch. Nothing is pushed or fetched. A
# wrapper: every decision lives in scripts/unit_door.py, which tests/test_unit_door.py calls in-process; tests/test_door_wrappers.py runs this as
# a process. `GH` and `DANGER_BIN` name the gh binary and danger.py's stand-in.
set -euo pipefail
unset CDPATH  # it makes `cd` print its target, corrupting $(cd … && pwd) when the script is invoked by a relative path

HERE="$(cd "$(dirname "$0")" && pwd)"
exec uv run --offline --no-project --python '>=3.11' python "$HERE/unit_door.py" "$@"
