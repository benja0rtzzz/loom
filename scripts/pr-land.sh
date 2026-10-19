#!/usr/bin/env bash
# pr-land.sh — the governor's merge door for a goal's PR, which lands as one squash commit whose message is its description. What
# the change touches decides whether it lands or is held for the maintainer, and no number a person or an agent guessed is an input
# (docs/protocols/module-routine.md, Landing). Raw `gh pr merge` is denied by scripts/tracker-guard.sh, so this is the
# only path. This is a wrapper: every decision (the arguments and their refusals, the holds and flags, the suite gate
# and the tooling tests it picks, the CPU figures and their flag, the description it squash-merges) lives in scripts/pr_land.py,
# which tests/test_pr_land.py calls in-process; tests/test_pr_doors.py runs this wrapper as a process (the part only a
# process shows: the calls in order, temp files under TMPDIR, the throwaway worktree gone on every exit path).
# `GH` (default `gh`) and `UV` (default `uv`: the suite's runner) are the binaries, and `DANGER_BIN` (default: scripts/danger.py through uv)
# the one that computes the holds, flags and harm — tests substitute stubs. `--dry-run` is the landing preview.
set -euo pipefail
# CDPATH makes `cd` print its target, corrupting $(cd … && pwd) captures when the script is invoked via a relative
# path — neutralize it.
unset CDPATH

HERE="$(cd "$(dirname "$0")" && pwd)"
export DOOR_UV="${UV:-uv}"  # `uv run` sets UV to itself for what it runs: the suite's runner travels under another name
exec uv run --offline --no-project --python '>=3.11' python "$HERE/pr_land.py" "$@"
