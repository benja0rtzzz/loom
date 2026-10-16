#!/usr/bin/env bash
# tracker-guard.sh — the PreToolUse hook entry (.claude/settings.json). The decisions are scripts/tracker_guard.py's, which the tests
# call in process; this wrapper only starts it. It is not an `exec`: a hook that exits non-zero blocks nothing, so when the guard cannot
# answer (python3 missing, the script gone or crashed) the wrapper refuses the call itself, never lets it through unread.
python3 "$(dirname "$0")/tracker_guard.py" && exit 0
printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"The tracker guard is broken (python3 exited %s), so this command was not checked and is refused. Report it to the governor; the governor fixes the guard."}}' "$?"
