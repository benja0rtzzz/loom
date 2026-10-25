"""Regression coverage for scripts/tracker_guard.py — the mechanism behind
"scripts/tracker.sh is the one door to the tracker" — and the wrapper that starts it.

The guard exists because the instruction was written twice (tracker.sh's header,
CLAUDE.md) and implemented nowhere: the deny list held only `git commit`, and
`gh api` was allow-listed outright, so the issue contract was advisory. These
cases pin both halves — mutating `gh issue` verbs, and `gh api` one flag away
from a write — plus the reads that must stay open.

Cases live in a table, never on a command line: a string-matching guard cannot
tell a quoted example from a real invocation, so a shell-embedded case would
trip the very hook under test. The table rows call the guard's entry in process;
the cases that run a process are the boundary: the wrapper as the hook runs it, the
payload on standard input, and a guard that cannot answer.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GUARD = _REPO_ROOT / "scripts" / "tracker-guard.sh"
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import path_guard  # noqa: E402
import tracker_guard  # noqa: E402

# Denied: every verb that changes tracker state, at any command boundary.
_DENIED = [
    "gh issue create --title x --body y",
    "cd /tmp && gh issue create --title x",
    "echo hi; gh issue comment 3 --body-file z",
    "true || gh issue reopen 5",
    "gh issue edit 2 --body-file f",
    # Milestones go through tracker.sh too: the door grew, the guard did not open.
    "gh issue edit 2 --milestone 'Public and honest'",
    "gh api --method POST repos/o/r/milestones -f title=x",
    "gh issue close 5",
    "gh issue delete 5",
    # `gh api` is allow-listed for polling, but these flags make it a write.
    "gh api repos/o/r/issues -f title=x",
    "gh api -X POST repos/o/r/issues",
    "gh api --method PATCH repos/o/r/issues/1",
    "gh api repos/o/r/issues --input body.json",
    # A GraphQL query is POST-shaped: refused as a read too. tracker.sh edits reads the history.
    "gh api graphql -f query=x -F number=7",
    # A short flag's value may be attached and a long one's joined with `=`: same writes.
    "gh api repos/o/r/issues -XPOST",
    "gh api -XPATCH repos/o/r/issues/1",
    "gh api -X=DELETE repos/o/r/issues/1",
    "gh api --method=POST repos/o/r/milestones",
    "gh api repos/o/r/issues -ftitle=x",
    "gh api graphql -Fnumber=7",
    "gh api repos/o/r/issues --field=title=x",
    "gh api repos/o/r/issues --raw-field=title=x",
    # Outside a reader's arguments and file-editing Python (the spec of 2026-10-21) the guard still reads command words, not
    # quoting: a boundary character inside quotes starts a call, so an example that carries one is refused.
    'echo "x; gh issue close 5"',
    # A quoted word of the command is no way past the rule: the same write, refused with the same reason.
    '"gh" issue create --title x --body y',
    "'gh' issue close 5",
    'g"h" issue edit 2 --body-file f',
    'gh "issue" comment 3 --body-file z',
    '"/usr/local/bin/gh" issue delete 5',
    'uv run --offline "gh" issue lock 5',
    'FOO=1 "gh" issue develop 5',
    '"gh" api -X POST repos/o/r/issues',
    '"/usr/local/bin/gh" api -X POST repos/o/r/issues',
    "gh api -X 'POST' repos/o/r/issues",
    'gh api -X "POST" repos/o/r/issues',
    'gh api --method="PATCH" repos/o/r/issues/1',
    'gh api -XPATCH repos/o/r/issues/1',
    'gh api repos/o/r/issues "-f" title=x',
    'gh api repos/o/r/issues "--input" body.json',
    '"gh" api graphql "-F" number=7',
    # A backslash in the word, or a `$` before a quote (ANSI-C or locale quoting), is quoting too.
    "g\\h issue close 5",
    "$'gh' issue create --title x",
]

# Denied: raw PR publish/land, each paired with the door its reason must name.
_PR_DENIED = [
    ("gh pr create --base main --title x --body y", "pr-open.sh"),
    ("git push -u origin HEAD && gh pr create --fill", "pr-open.sh"),
    ("gh pr merge 7 --rebase --delete-branch", "pr-land.sh"),
    ("echo ok; gh pr merge 7 --squash", "pr-land.sh"),
    ("true || gh pr merge 7", "pr-land.sh"),
    # behind a wrapper, a group or a path, a raw gh write is still a call
    ("timeout 9 gh pr merge 1", "pr-land.sh"),
    ("{ gh pr merge 1; }", "pr-land.sh"),
    ("sleep 1 & gh pr merge 1", "pr-land.sh"),
    ("uv run --offline bash -c 'gh pr merge 1'", "pr-land.sh"),
    ("/opt/homebrew/bin/gh pr create --fill", "pr-open.sh"),
    ('echo "x; gh pr merge 7"', "pr-land.sh"),  # a boundary character inside quotes, as in _DENIED
    # A quoted word or wrapper before the gh write: the same door, the same reason.
    ('"gh" pr merge 7 --squash', "pr-land.sh"),
    ("'gh' pr create --fill", "pr-open.sh"),
    ('"/usr/local/bin/gh" pr create --fill', "pr-open.sh"),
    ('gh "pr" merge 7', "pr-land.sh"),
    ('gh pr "merge" 7', "pr-land.sh"),
    ('g"h" pr merge 7', "pr-land.sh"),
    ('uv run --offline "gh" pr merge 1', "pr-land.sh"),
    ('FOO=1 "gh" pr merge 1', "pr-land.sh"),
    ('"timeout" 9 "gh" pr merge 1', "pr-land.sh"),
    ('echo ok; "gh" pr merge 7', "pr-land.sh"),
    ('"git" push -u origin HEAD && "gh" pr create --fill', "pr-open.sh"),
    ("g\\h pr merge 7", "pr-land.sh"),
    ("$'gh' pr merge 7", "pr-land.sh"),
    ('$"gh" pr create --fill', "pr-open.sh"),
]

# Denied: there are no comments, and a PR body is written only by its doors; the reason says which.
_NO_COMMENTS = "There are no comments"
_NONE_POSTED = "posts a comment, and there are none"
_PR_WRITE_DENIED = [
    ("gh pr comment 7 --body x", _NO_COMMENTS),
    ("true && gh pr comment 7 -F f", _NO_COMMENTS),
    ("gh pr review 7 --comment -b x", _NO_COMMENTS),
    ("gh pr review 7 --approve", _NO_COMMENTS),
    ("gh pr edit 7 --body x", "pr-open.sh"),
    ("gh pr edit 7 -b x", "pr-open.sh"),
    ("gh pr edit 7 --body-file f", "pr-open.sh"),
    ("gh pr edit 7 --title t -F f", "pr-open.sh"),
    ("echo x; gh pr edit 7 --add-label y --body z", "pr-open.sh"),
    # The attached and `=` spellings of the same flags (`-bfoo` was the one that slipped by).
    ("gh pr edit 7 -bfoo", "pr-open.sh"),
    ("gh pr edit 7 -Ffile", "pr-open.sh"),
    ("gh pr edit 7 -b=foo", "pr-open.sh"),
    ("gh pr edit 7 --body=foo", "pr-open.sh"),
    ("gh pr edit 7 --body-file=f", "pr-open.sh"),
    ("gh pr edit 7 --title t -bfoo", "pr-open.sh"),
    ("true && gh pr edit 7 --add-label y -Ff", "pr-open.sh"),
    # close and reopen take a comment too, in every spelling of the flag.
    ("gh pr close 7 --comment x", _NONE_POSTED),
    ("gh pr close 7 -c x", _NONE_POSTED),
    ("gh pr close 7 --comment=x", _NONE_POSTED),
    ("gh pr close 7 -cfoo", _NONE_POSTED),
    ("gh pr close 7 --delete-branch --comment x", _NONE_POSTED),
    ("gh pr close 7 -dc x", _NONE_POSTED),
    ("true && gh pr close 7 -c f", _NONE_POSTED),
    ("gh pr reopen 7 -c x", _NONE_POSTED),
    ("gh pr reopen 7 --comment x", _NONE_POSTED),
    ("gh pr reopen 7 --comment=x", _NONE_POSTED),
    ("gh pr reopen 7 -cfoo", _NONE_POSTED),
    # A quoted word or flag is the same write, with the reason the bare form gets.
    ('"gh" pr comment 7 --body x', _NO_COMMENTS),
    ("'gh' pr review 7 --approve", _NO_COMMENTS),
    ('gh pr "review" 7 --approve', _NO_COMMENTS),
    ('"gh" pr edit 7 "--body" x', "pr-open.sh"),
    ('"gh" pr edit 7 --body-file "f"', "pr-open.sh"),
    ('gh pr edit 7 -"b"x', "pr-open.sh"),
    ('gh pr edit 7 "-F"f', "pr-open.sh"),
    ('"gh" pr close 7 "--comment" x', _NONE_POSTED),
    ("'gh' pr close 7 -c x", _NONE_POSTED),
    ('gh pr reopen 7 -"c"x', _NONE_POSTED),
    ('"gh" pr close 7 -d"c" x', _NONE_POSTED),
    ("g\\h pr review 7 --approve", _NO_COMMENTS),
]

# Allowed: reads, the wrapper itself, and unrelated commands. The wrapper's own
# `gh issue create` is invisible to the guard — it runs inside the script, not
# in a Bash command string. That is the whole layering.
_ALLOWED = [
    "gh issue list --state open",
    "gh issue view 1",
    "gh issue status",
    "gh api repos/benja0rtzzz/loom",
    "gh api repos/o/r/issues --paginate",
    "scripts/tracker.sh create goal --title x --body-file f --milestone m",
    "scripts/tracker.sh create goal --title x --body-file f --no-milestone",
    "scripts/tracker.sh create milestone --title x --body-file f",
    "scripts/tracker.sh lint milestone f",
    "scripts/tracker.sh edit milestone T --body-file f --title U",
    "scripts/tracker.sh close milestone T",
    "scripts/tracker.sh move 3 'Public and honest'",
    "scripts/tracker.sh edit 3 --body-file f",
    "gh pr view 7 --json commits",
    "gh pr list --state open",
    "gh pr diff 7 --name-only",
    "gh pr checks 7",
    "gh pr edit 7 --add-label needs-maintainer",
    "gh pr edit 7 --add-label x --remove-label y",
    "gh pr edit 7 --title t",
    # The body flag after another command is that command's, not pr edit's.
    "gh pr edit 7 --add-label x && echo -b y",
    "gh pr edit 7 --add-label x && echo -bfoo",
    "gh pr edit 7 --add-label bug --title t",
    # Closing and reopening without a comment stay open, as does a `-c` of another command.
    "gh pr close 7",
    "gh pr reopen 7",
    "gh pr close 7 --delete-branch",
    "gh pr close 7 -d",
    "gh pr close 7 && echo -c y",
    # A read method stays a read, attached or not.
    "gh api -XGET repos/o/r/issues",
    "gh api --method=GET repos/o/r/issues",
    "scripts/tracker.sh edits 223 --count",
    "scripts/pr-open.sh 38 --msg-file f --danger 3",
    "scripts/pr-land.sh 7 --dry-run",
    "git status",
    "uv run --offline pytest -q",
    # A verb named in quotes with no boundary character before it is text, not a call.
    'echo "gh issue close 5"',
    'echo "gh pr merge 7"',
    # Quoted reads stay reads, and a quoted gh word that is only an argument is text.
    '"gh" pr view 7',
    '"gh" issue list',
    '"gh" pr list --state open',
    '"gh" api -X "GET" repos/o/r/issues',
    '"gh" api repos/o/r/issues --paginate',
    '"gh" pr edit 7 --add-label x',
    '"gh" pr close 7',
    '"gh" pr reopen 7 --delete-branch',
    '"git" status',
    '"git" log --oneline',
    '"/usr/bin/git" status',
    'echo "gh" pr merge 7',
    "g\\h pr view 7",
    # A pinned gap, by decision: a command word built from a variable is not read; the OS sandbox is behind it.
    "X=gh; $X pr merge 7",
]


def _answer(payload: dict) -> dict | None:
    """The guard's decision on a PreToolUse payload, in process; None when it says nothing."""
    status, out = tracker_guard.main(json.dumps(payload))
    # A hook that exits non-zero is broken, not denying — that distinction is
    # the difference between a gate and a wedged session, so assert it here.
    assert status == 0, f"guard exited {status}"
    return json.loads(out) if out else None


def _decide(command: str, agent: str | None = None) -> dict | None:
    """Run the guard on a PreToolUse payload; return its decision, or None. A payload
    carries `agent_id` only when a subagent makes the call (the main session has none)."""
    return _answer({"tool_input": {"command": command}, "cwd": str(_REPO_ROOT), **({"agent_id": agent} if agent is not None else {})})


@pytest.mark.parametrize("command", _DENIED)
def test_tracker_writes_are_denied(command):
    decision = _decide(command)
    assert decision is not None, f"guard permitted a tracker write: {command}"
    output = decision["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    # The reason has to name the door, or the guard just blocks without teaching.
    assert "tracker.sh" in output["permissionDecisionReason"]


@pytest.mark.parametrize(("command", "door"), _PR_DENIED)
def test_raw_pr_create_and_merge_are_denied(command, door):
    decision = _decide(command)
    assert decision is not None, f"guard permitted a raw PR write: {command}"
    output = decision["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert door in output["permissionDecisionReason"]


@pytest.mark.parametrize(("command", "door"), _PR_WRITE_DENIED)
def test_pr_comments_and_body_edits_denied(command, door):
    decision = _decide(command)
    assert decision is not None, f"guard permitted a capped PR write: {command}"
    output = decision["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert door in output["permissionDecisionReason"]


@pytest.mark.parametrize("command", [c for c in _DENIED if "comment" in c] + [c for c, _ in _PR_WRITE_DENIED])
def test_no_denial_names_a_comment_door(command):
    """There is no comment door: a denial that sends the caller to one would be a dead end."""
    reason = _decide(command)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "tracker.sh comment" not in reason


@pytest.mark.parametrize("command", _ALLOWED)
def test_reads_and_the_wrapper_are_permitted(command):
    assert _decide(command) is None, f"guard denied a permitted command: {command}"


def test_empty_command_is_permitted():
    """A payload with no command is not a tracker write — fail open, quietly."""
    assert _decide("") is None


# Denied to every agent, the governor included: a raw push, in the forms the guard reads (command words).
_PUSHES = [
    "git push",
    "git push origin HEAD",
    "git -C . push",
    "git -c core.hooksPath=x push",
    "git --no-pager push --force-with-lease",
    "/usr/bin/git push",
    "FOO=1 git push",
    "FOO='a b' git push",
    "(git push)",
    "echo $(git push)",
    "cd x && git push",
    "true || git push",
    "git  push",
    "git\tpush",
    "bash -c \"git push\"",
    "sh -c 'git push'",
    "eval git push",
    "echo main | xargs git push origin",
    "env git push",
    "time git push",
    "if true; then git push; fi",
    "git send-pack origin main",
    # A path-qualified wrapper, and the wrappers that take flags or a value.
    "/bin/bash -c \"git push\"",
    "/usr/bin/env git push",
    "timeout 30 git push",
    "nice -n 5 git push",
    "sudo -u x git push",
    "env -u X git push",
    "xargs -n 1 git push",
    "uv run --offline bash -c 'git push'",
    "bash -o pipefail -c 'git push'",
    # A group, a background, a negation, a backslash, a quoted option value.
    "{ git push; }",
    "sleep 1 & git push",
    "! git push",
    "\\git push",
    "git -C \"my dir\" push",
    'echo "x; git push"',  # a boundary character inside quotes starts a call
    # A quoted git word, flag or wrapper: the push is the push, whatever the quotes around its words.
    '"git" push',
    "'git' push --force",
    '"git" -C x push',
    '"git" "push" origin HEAD',
    '"/usr/bin/git" push origin HEAD',
    'g"i"t push',
    '"git" --no-pager push',
    'uv run --offline "git" push',
    'uv "run" --offline git push',
    'FOO=1 "git" push',
    'FOO="a b" "git" push',
    '"env" "git" push',
    'timeout 30 "git" push',
    '"/bin/bash" -c "git push"',
    "gi\\t push",
    "$'git' push",
]
# Allowed: git that is not a push, and the words "git push" as an argument (a call starts a command).
_NOT_PUSHES = [
    "git status",
    "git pull --rebase",
    "git fetch origin main",
    "git log --grep push",
    "git remote -v",
    "git add scripts/pr-open.sh",
    "echo git push",
    "grep -rn \"git push\" docs/",
    "printf 'git push\\n'",
    "./legit push",
    "timeout 5 git status",
    "xargs -n 1 echo git push",
    "git -C \"my dir\" status",
    'echo "git push"',
    # Quoted reads of git and an argument that names a quoted git push stay allowed.
    '"git" status',
    '"git" log --grep push',
    '"git" -C x status',
    '"git" pull --rebase',
    'echo "git" push',
    'grep "git" push docs/',
]
# A door named inside quotes, probed on the guard as it stands and pinned either way (the spec of 2026-10-21 lets it read a
# reader's arguments and file-editing Python as text; everything else is read as command words). A quoted door is a call for a worker exactly when
# something puts it where a call starts: a boundary character inside the quotes (`;` `&&` `|` `(`), the start of a
# line of the quoted text or of a heredoc, a `-c` value the quote is read as, or a pipe into a shell. A door after
# plain words, a `#` or a quote that opens the text is only text.
_QUOTED_DOOR_CALLS = [
    'bash -c "scripts/tracker.sh close goal 3"',
    "sh -c 'scripts/pr-open.sh 5'",
    'echo "wait; scripts/pr-open.sh 1"',
    'echo "ok; then scripts/pr-land.sh 7"',
    'echo "a && scripts/tracker.sh close goal 3"',
    'echo "a | scripts/pr-land.sh 2"',
    'echo "(scripts/pr-open.sh 1)"',
    "echo 'it ends; scripts/pr-land.sh 7'",
    'echo "note:\nscripts/pr-open.sh 1"',
    "cat <<EOF\nscripts/pr-open.sh 1\nEOF",
    'bash -c "echo scripts/pr-open.sh"',
    'echo "scripts/pr-open.sh 1" | bash',
]
_QUOTED_DOOR_READS = [
    'echo "then run scripts/pr-land.sh 7"',
    "echo 'then run scripts/pr-land.sh 7'",
    'echo "then scripts/pr-land.sh 7"',
    'echo "run: scripts/pr-open.sh 1"',
    'echo "see scripts/tracker.sh edits 1"',
    'echo "note:\nrun scripts/pr-open.sh 1"',
    "cat <<EOF\nrun scripts/pr-open.sh 1\nEOF",
    'echo "done" # scripts/pr-open.sh 1',
    'sh -c "echo then run scripts/pr-land.sh 7"',
    'grep -n "scripts/pr-open.sh 1" docs/protocols/module-routine.md',
    'printf "scripts/pr-land.sh 7\\n"',
]
# The Python files the wrappers run are doors too (the logic moved there, and a shell never has to be asked for): each
# invocation form of the wrappers, with python, python3 or `uv run ... python` in front, and the module spelling.
_PYTHON_DOOR_CALLS = [
    "scripts/pr_open.py 214 --amend",
    "python3 scripts/\"tracker\".py edits 1",
    "./scripts/pr_land.py 235 --record",
    "/abs/path/scripts/tracker.py edits 1",
    "\"$ROOT/scripts/pr_open.py\" 1",
    "python scripts/pr_land.py 235 --outcome x",
    "python3 scripts/tracker.py create goal --title x",
    "python3.11 scripts/pr_open.py 1",
    "/usr/bin/python3 scripts/tracker.py edits 1",
    ".venv/bin/python scripts/pr_land.py 7",
    "python -u scripts/tracker.py edit 1 --body-file f",
    "python -W error scripts/tracker.py edit 1 --body-file f",
    "python \"$ROOT/scripts/tracker.py\" create",
    "uv run --offline --no-project python scripts/tracker.py create goal --title x",
    "uv run --offline --no-project --python '>=3.11' python scripts/pr_land.py 7",  # the wrappers' own spelling
    "uv run --offline --package loom python scripts/pr_open.py 1",
    "uv run --offline scripts/tracker.py edits 1",  # uv runs a script by its path
    "GH=gh python scripts/pr_land.py 7",
    "env GH=x python3 scripts/tracker.py create",
    "cd scripts && python tracker.py edits 1",
    "cd scripts && ./pr_land.py 1",
    "x=$(python scripts/tracker.py edits 1 --count)",
    "echo x | xargs python scripts/tracker.py",
    "timeout 60 python scripts/pr_land.py 7",
    "nice -n 5 python3 scripts/tracker.py create",
    "sudo -u x python scripts/pr_open.py 1",
    "bash -c \"python scripts/pr_open.py 1\"",
    "sh -c 'uv run --offline python scripts/tracker.py create'",
    "if true; then python scripts/pr_land.py 1; fi",
    "git status; python scripts/pr_open.py 1",
    "{ python scripts/pr_open.py 1; }",
    "(python3 scripts/tracker.py create)",
    "sleep 1 & python scripts/pr_open.py 1",
    "! python scripts/tracker.py create",
    "\\python scripts/tracker.py create",
    "exec python3 scripts/pr_land.py 1",
    # The module spelling (`-m scripts.tracker` runs from the checkout's root; `-m pr_land` from scripts/).
    "python -m pr_land 7",
    "python3 -m tracker edits 1",
    "python -u -m scripts.tracker create",
    "python -W error -m pr_open 1",
    "uv run --offline python -m scripts.tracker create",
    "cd scripts && python3 -m pr_open 1",
    # Every `-m` spelling the shell reads: attached, last in a flag cluster, quoted (a quote may wrap the `-m` too).
    "python3 -mtracker edits 1",
    "cd scripts && python3 -mtracker edits 1",
    "PYTHONPATH=scripts python3 -mpr_land 7",
    "python3 -Im pr_open 1",
    "python3 -OOm pr_open 1",
    "python -Bm tracker edits 1",
    "python3 -Imtracker edits 1",
    "python3 -mscripts.tracker edits 1",
    'python3 -m "tracker" edits 1',
    "python3 -m 'tracker' edits 1",
    'python3 -m "scripts.pr_land" 1',
    'python3 "-m" tracker edits 1',
    'FOO="a b" python3 -mtracker edits 1',
    # A module word the shell would expand or join is unreadable: refused, fail closed.
    'python3 -m tr"acker edits 1',
    "python3 -m $DOOR 1",
    "python3 -m $(echo tracker) 1",
    # A quoted interpreter or wrapper word is still the interpreter: a double or single quote, a quoted path, a quoted uv.
    '"python3" -m tracker edits 1',
    '"python3" scripts/tracker.py edits 1',
    "'python3' -m tracker edits 1",
    "'python3' scripts/pr_land.py 1",
    '"/usr/bin/python3" -m tracker edits 1',
    '"/usr/bin/python3" scripts/tracker.py edits 1',
    '"python3" -mtracker edits 1',
    '"uv" run --offline python -m tracker edits',
    'uv "run" --offline python scripts/pr_land.py 7',
    # A quoted, split or escaped python word is the interpreter too: the quotes and the backslash are the shell's.
    '"py"thon3 -m tracker edits 1',
    "'pyt'hon3 scripts/tracker.py edits 1",
    'p\\ython3 -m tracker edits 1',
    'py"thon"3 scripts/pr_land.py 1',
    # A door fed to python.
    "python - < scripts/tracker.py",
    "python3 < scripts/pr_open.py",
    "python3 -u - create < ./scripts/tracker.py",
    "cat scripts/pr_land.py | python",
    "cat scripts/tracker.py | python3 - create",
    # A syntax check names a door where the interpreter's value would sit, so it is read as a call: refused, as
    # `bash -n scripts/pr-open.sh` is. Pinned, not wished away: the reader is crude on purpose.
    "python -m py_compile scripts/tracker.py",
    "bash -n scripts/pr-open.sh",
]
# The libraries have no entry point (run, they define and print nothing): a worker may run them, and the Python it
# runs for itself (another module's `-m`, a `-c` text), whatever the other words of the line.
_PYTHON_DOOR_READS = [
    "cat scripts/pr_open.py",
    "grep -n MAX_BODY_EDITS scripts/pr_door.py",
    "sed -n 1,40p scripts/pr_land.py",
    "git diff scripts/tracker.py",
    "git add scripts/pr_open.py scripts/pr_land.py scripts/tracker.py scripts/pr_door.py scripts/tooling_map.py",
    "uv run --offline pytest tests/test_pr_open.py tests/test_pr_land.py tests/test_tracker_contract.py -q",
    "uv run --offline python -m pytest tests/test_pr_land.py -q",
    "python -m pytest -k tracker",
    "python -m pytest -m tracker",  # a marker named like a door is pytest's -m, not python's
    "python3 -m pytest tests/test_pr_doors.py -q",
    "python3 scripts/govlog.py unit set GW --step 1/5 --next x",
    "uv run --offline --no-project --python '>=3.11' python scripts/danger.py outcome --base main --head HEAD",
    "uv run --offline python scripts/kinds.py tree",
    "python scripts/pr_door.py",
    "python3 scripts/tooling_map.py",
    "uv run --offline python -c \"import tooling_map, pr_door\"",
    "python scripts/mytracker.py",
    "python scripts/test_tracker.py",
    "python scripts/tracker.py.bak",
    "python -m tracker_notes",
    "echo python scripts/tracker.py",
    "cat scripts/pr_open.py | head -5",
    "git log -p scripts/tracker.py | less",
    "ruff check scripts/pr_land.py scripts/tracker.py",
    "python3 -c \"gh pr merge 1\"",  # Python text, not a call: only the doors read python as a wrapper
    # Another module's `-m`, quoted or not, is no door.
    "python3 -m pytest -q tests/test_tracker_contract.py -k tracker",
    "python3 -m json.tool x.json",
    'python3 -c "print(1)"',
    "uv run --offline python -m pytest -q tests/test_pr_land.py",
    "grep -n pr_land scripts/tooling_map.py",
    "python3 -m trackerish",
    'python3 -m "json.tool" x.json',
    # A quoted python or json.tool stays what it is: another module, or Python text.
    '"python3" -m pytest -q tests/test_pr_land.py',
    '"python3" -m json.tool x.json',
    '"python3" -c "print(1)"',
    # A split or quoted python word that runs no door is still allowed.
    '"py"thon3 -m pytest -q tests/test_pr_land.py',
    '"py"thon3 -m json.tool x.json',
]
# The doors in each invocation form: a worker is refused every one, the main session none.
_DOOR_CALLS = [
    "scripts/pr-open.sh 214 --amend",
    # Quotes inside a door's file name are read as the shell reads them.
    "bash scripts/pr-o\"pen\".sh 1",
    "bash scripts/\"pr-open.sh\" 1",
    "./scripts/pr-land.sh 235 --record",
    "scripts/tracker.sh edit 1 --body-file f",
    "bash scripts/pr-land.sh 235",
    "bash -x scripts/pr-open.sh 1",
    "sh ./scripts/tracker.sh edits 214",
    "cd scripts && ./tracker.sh edits 1",
    "/abs/path/scripts/pr-open.sh 1",
    "\"$ROOT/scripts/pr-open.sh\" 1",
    "GH=gh scripts/pr-land.sh 7",
    "env GH=x scripts/tracker.sh create",
    "bash -c \"scripts/pr-open.sh 1\"",
    "x=$(scripts/tracker.sh edits 1 --count)",
    "echo x | xargs scripts/tracker.sh",
    "source scripts/tracker.sh",
    "if true; then scripts/pr-land.sh 1; fi",
    "git status; scripts/pr-open.sh 1",
    # A path-qualified wrapper, and the wrappers that take flags or a value; `uv run` is the repo's own prefix.
    "/usr/bin/env bash scripts/pr-open.sh 1",
    "/bin/bash scripts/pr-land.sh 1",
    "timeout 60 scripts/pr-land.sh 7",
    "nice -n 5 scripts/tracker.sh create",
    "sudo -u x scripts/pr-open.sh 1",
    "env -u X scripts/pr-open.sh 1",
    "xargs -n 1 scripts/tracker.sh",
    "uv run --offline bash scripts/pr-open.sh 1",
    "uv run --offline --package loom sh scripts/pr-land.sh 1",
    "bash -o pipefail scripts/pr-open.sh 1",
    # A group, a background, a negation, a backslash.
    "{ scripts/pr-open.sh 1; }",
    "sleep 1 & scripts/pr-open.sh 1",
    "! scripts/tracker.sh create",
    "\\scripts/tracker.sh create",
    # A door fed to a shell.
    "bash -s -- 1 < scripts/pr-open.sh",
    "sh < scripts/tracker.sh",
    "cat scripts/pr-open.sh | bash",
    "cat scripts/pr-land.sh | sh -s",
    # The same quoting on a shell or a wrapper before a door: quoted, single-quoted, a quoted path, a quoted uv, a pipe.
    '"bash" scripts/pr-land.sh 7',
    '"sh" scripts/tracker.sh edits 1',
    "'bash' scripts/pr-open.sh 1",
    '"/bin/bash" scripts/pr-open.sh 1',
    '"uv" run --offline bash scripts/pr-land.sh 1',
    '"bash" -s < scripts/pr-open.sh',
    '"/bin/bash" -s < scripts/pr-open.sh',
    'cat scripts/pr-open.sh | "bash"',
    # A quoted, split or escaped shell or wrapper word is the shell too, behind a wrapper, a pipe or a redirect.
    'ba"sh" scripts/pr-land.sh 1',
    'b\\ash scripts/pr-land.sh 1',
    '"ba"sh scripts/pr-land.sh 1',
    '"s"h scripts/tracker.sh edits 1',
    'uv "ru"n --offline ba"sh" scripts/pr-open.sh 1',
    'cat scripts/pr-open.sh | ba"sh"',
    'ba"sh" -s < scripts/pr-open.sh',
    *_QUOTED_DOOR_CALLS,
    *_PYTHON_DOOR_CALLS,
]
# Reading, staging or testing around a door is not running it; the worker's own checkpoint stays.
_DOOR_READS = [
    "cat scripts/pr-open.sh",
    "grep -n MAX_EDITS scripts/tracker.sh",
    "sed -n 1,40p scripts/pr-land.sh",
    "git diff scripts/tracker.sh",
    "git add scripts/pr-open.sh scripts/pr-land.sh",
    "uv run --offline pytest tests/test_pr_doors.py -q",
    "uv run --offline python scripts/govlog.py unit set GW --step 1/5 --next x",
    "echo scripts/pr-open.sh",
    "bash scripts/setup-hooks.sh",
    "scripts/tracker.sh.bak",
    "cat scripts/pr-open.sh | head -5",
    "git log -p scripts/pr-open.sh | less",
    "timeout 60 uv run --offline pytest -q",
    "sudo -u x ls scripts/tracker.sh",
    "uv run --offline bash scripts/setup-hooks.sh",
    # A quoted wrapper or reader around a door's name, which runs no door.
    '"bash" scripts/setup-hooks.sh',
    '"cat" scripts/pr-open.sh',
    '"uv" run --offline pytest -q tests/test_pr_doors.py',
    'ba"sh" scripts/setup-hooks.sh',
    'echo "ba"sh scripts/pr-land.sh',
    *_QUOTED_DOOR_READS,
    *_PYTHON_DOOR_READS,
]


@pytest.mark.parametrize("command", _PUSHES)
def test_a_raw_push_is_denied(command):
    decision = _decide(command)
    assert decision is not None, f"guard permitted a raw push: {command}"
    output = decision["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "Agents never push raw" in output["permissionDecisionReason"]


@pytest.mark.parametrize("command", ["git push", "git -C . push", "bash -c 'git push'"])
def test_a_worker_gets_no_push_either(command):
    decision = _decide(command, agent="a-worker")
    assert decision is not None, f"guard permitted a worker's raw push: {command}"
    assert "Agents never push raw" in decision["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("command", _NOT_PUSHES)
def test_what_is_not_a_push_is_permitted(command):
    assert _decide(command) is None, f"guard denied a command that is no push: {command}"


@pytest.mark.parametrize("command", _DOOR_CALLS)
def test_a_worker_is_denied_the_doors(command):
    decision = _decide(command, agent="a-worker")
    assert decision is not None, f"guard let a worker run a door: {command}"
    output = decision["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "Workers write no GitHub" in output["permissionDecisionReason"]


@pytest.mark.parametrize("command", _DOOR_CALLS[:5])
def test_the_main_session_keeps_the_doors(command):
    """The agent check comes first, so what a form looks like never matters to the main session."""
    assert _decide(command) is None, f"guard denied the governor a door: {command}"


@pytest.mark.parametrize("command", _QUOTED_DOOR_CALLS + _QUOTED_DOOR_READS)
def test_main_keeps_quoted_doors(command):
    """A quoted door the guard reads as a call is still the main session's: the agent check comes first."""
    assert _decide(command) is None, f"guard denied the governor a quoted door: {command!r}"


@pytest.mark.parametrize("command", _PYTHON_DOOR_CALLS)
def test_main_keeps_the_python_doors(command):
    """The Python files the wrappers run are the governor's too: the agent check comes first, whatever the form."""
    assert _decide(command) is None, f"guard denied the governor a python door: {command!r}"


def test_empty_agent_id_is_main_session():
    assert _decide("scripts/pr-open.sh 1", agent="") is None


@pytest.mark.parametrize("command", _DOOR_READS)
def test_a_worker_may_read_around_the_doors(command):
    assert _decide(command, agent="a-worker") is None, f"guard denied a worker a command that runs no door: {command}"


# The guard refuses what reaches GitHub or main. Text that runs nothing is no call: a reader's arguments (a grep's alternation put a door's name
# after a `|`) and the program a python is given (a read of a door, rows that name the verbs the rules refuse). The first row is the command a
# worker was refused for; every row is permitted to a worker and to the main session.
_TEXT_ONLY = [
    'grep -n "commit-msg\\|pr_open.py" tests/test_devloop_handlers.py',
    "grep -n 'a\\|scripts/pr-open.sh' docs/protocols/module-routine.md",
    'grep -rn -E "tracker.py|pr_land.py" scripts/ | head -5',
    "fgrep -c 'x; scripts/tracker.sh' f",
    "grep -rn 'git push' docs/ | wc -l",
    "python3 -c \"print(open('scripts/tracker.py').read()[:40])\"",
    "uv run --offline python -c \"import pathlib; (pathlib.Path('scripts/tracker.sh').exists())\"",
    "FOO=1 python3 -u -c 'print(1); (\"scripts/pr-land.sh\")'",
    "python3 - <<'EOF'\nrows = [\n    \"git push origin HEAD\",\n    \"git commit -m x\",\n    \"gh issue create --title x\",\n    \"gh pr merge 7\",\n    \"scripts/pr-open.sh 1\",\n]\nEOF",
    "python3 <<'EOF'\n\"gh pr create --fill\"\nEOF",
    "python3 - <<EOF\n\"git push\"\nEOF",
    "python3 - <<-'EOF'\n\t\"git push\"\n\tEOF",
    "cd sub && python3 - <<'EOF'\n\"git push\"\nEOF\nuv run --offline pytest -q",
    "python3 - <<'A' && python3 - <<'B'\n\"git push\"\nA\n\"gh pr merge 7\"\nB",
    # plain Python that only edits files, in each spelling that reaches the guard
    "python3 -c \"import pathlib; p = pathlib.Path('f'); p.write_text(p.read_text() + 'git push')\"",
    "python3 - <<'EOF'\nimport json, pathlib, re\np = pathlib.Path('docs/x.md')\np.write_text(re.sub('a', 'gh pr merge 7', p.read_text()))\nEOF",
    "uv run --offline python -c \"open('f', 'w').write('scripts/pr-open.sh 1')\"",
    # readers: rg, git grep and git log, bare or behind env, command, timeout N
    'rg -n "commit-msg|pr_open.py" tests/',
    "rg -e 'a|git push' docs/ | head -3",
    "git grep -n 'a|scripts/pr-open.sh' -- docs",
    "git --no-pager grep -n 'x; git push' docs",
    "git log --oneline --grep='x; git push'",
    "git -C sub log -S 'a|scripts/tracker.sh'",
    "timeout 5 grep -rn 'a|scripts/pr-open.sh' docs",
    "env LC_ALL=C grep -rn 'a|scripts/pr-open.sh' docs",
    "command grep -n 'x; git push' f",
    "uv run --offline timeout 9 rg 'a|scripts/pr-land.sh' docs",
]
_DOORS_REFUSED = "Workers write no GitHub"
_PUSH, _MERGE = "Agents never push raw", "pr-land.sh"
# Python that can start a process runs what it names: every spelling is read whole, so a refused verb inside stays refused. One row per
# alternative of RUNS, each the only one in its row.
_STARTERS = ["o.system('git push')", "o.popen('git push')", "p.Popen('git push')", "o.execv('git push', [])", "o.spawnl('git push', 0)",
             "subprocess.check_output('git push')", "run('git push', shell=True)", "eval(a('git push'))", "__import__('os').x('git push')",
             "importlib.import_module('os').x('git push')", "runpy.run_path('git push')", "ctypes.CDLL(None).x('git push')",
             "getattr(o, 'x')('git push')"]
# Text beside a call is still a call, and anything the guard cannot read as a shell does is read whole: (command, agent, reason).
_CALLS_BESIDE_TEXT = [
    ("grep x f; scripts/pr-open.sh 1", "a-worker", _DOORS_REFUSED),
    ("grep x f && gh issue create --title x", None, "scripts/tracker.sh"),
    ("grep -n x f; git push", None, "Agents never push raw"),
    ("grep x f |\nscripts/pr-open.sh 1", "a-worker", _DOORS_REFUSED),
    ("grep x f |& bash scripts/pr-open.sh", "a-worker", _DOORS_REFUSED),
    ('grep "scripts/pr-open.sh" f | bash', "a-worker", _DOORS_REFUSED),
    ('python3 -c "print(1)"; scripts/tracker.sh create', "a-worker", _DOORS_REFUSED),
    ("python3 -c \"print('scripts/pr-open.sh 1')\" | bash", "a-worker", _DOORS_REFUSED),
    ('python3 -c "$(scripts/pr-open.sh 1)"', "a-worker", _DOORS_REFUSED),
    ('python3 -c "`scripts/pr-open.sh 1`"', "a-worker", _DOORS_REFUSED),
    ("python3 - <<EOF\n$(scripts/pr-open.sh 1)\nEOF", "a-worker", _DOORS_REFUSED),
    ("python3 - <<'EOF'\nx = 1\nEOF\nscripts/pr-open.sh 1", "a-worker", _DOORS_REFUSED),
    ("python3 - <<'EOF'\nx = 1\nEOF\ngit push", None, "Agents never push raw"),
    ('python3 -c "x"\ngh pr merge 7', None, "pr-land.sh"),
    ("grep 'unclosed f; scripts/pr-open.sh 1", "a-worker", _DOORS_REFUSED),
    ("cat scripts/tracker.py | python3 - create", "a-worker", _DOORS_REFUSED),
    ("python3 -u - create < ./scripts/tracker.py", "a-worker", _DOORS_REFUSED),
    ("python3 -m pr_open 1 <<'EOF'\nx\nEOF", "a-worker", _DOORS_REFUSED),
    # Python that starts a process, in each spelling a program reaches the guard
    ("python3 -c \"import os; os.system('git push origin main')\"", None, _PUSH),
    ("python3 -c \"import subprocess; subprocess.run('gh pr merge 7', shell=True)\"", None, _MERGE),
    ("python3 - <<'EOF'\nimport os\nos.system('git push origin main')\nEOF", None, _PUSH),
    ("python3 - <<'EOF'\nimport subprocess\nsubprocess.run('gh pr merge 7', shell=True)\nEOF", None, _MERGE),
    ("uv run --offline python -c \"import os; os.system('scripts/pr-open.sh 1')\"", "a-worker", _DOORS_REFUSED),
    ("A=1 python3 -u -c \"import os; os.popen('scripts/tracker.sh create')\"", "a-worker", _DOORS_REFUSED),
    ("python3 -c \"import pty; pty.spawn('git push')\"", None, _PUSH),
    ("python3 -c \"print('git push')\" | python3 -c \"import os; os.system(input())\"", None, _PUSH),
    # a pipe into a subshell is a pipe into a shell, whatever the spacing
    ("python3 -c \"print('git push')\" | (bash)", None, _PUSH),
    ("python3 -c \"print('git push')\" | ( sh )", None, _PUSH),
    ("python3 -c \"print('git push')\" |& ( sh )", None, _PUSH),
    ("python3 -c \"print('git push')\" |\n( ( sh ) )", None, _PUSH),
    ("python3 - <<'EOF' | (sh)\nprint('git push')\nEOF", None, _PUSH),
    ("cat <<'EOF' | (sh)\ngit push\nEOF", None, _PUSH),
    ("python3 -c \"print('git push')\" | ( cd d; sh )", None, _PUSH),
    # what can write or run is no reader, and an option that runs a command makes a reader none
    ("sed 'a|git push' f", None, _PUSH),
    ("awk '{print}; git push' f", None, _PUSH),
    ("rg --pre 'x;git push' a docs", None, _PUSH),
    ("rg --hostname-bin='x;git push' a docs", None, _PUSH),
    ("git grep -Osh 'x;git push'", None, _PUSH),
    ("git grep --open-files-in-pager='x;git push' a", None, _PUSH),
    ("env -u grep sh -c 'a;git push'", None, _PUSH),
    ("timeout -k 1 5 grep -n 'a|git push' f", None, _PUSH),
    ("git -c core.pager=x log --grep 'a|git push'", None, _PUSH),
]


@pytest.mark.parametrize("starter", _STARTERS)
@pytest.mark.parametrize("form", ["python3 -c \"{}\"", "python3 - <<'EOF'\n{}\nEOF"], ids=["-c", "heredoc"])
def test_a_process_starting_python_is_read(starter, form):
    decision = _decide(form.format(starter))
    assert decision is not None and _PUSH in decision["hookSpecificOutput"]["permissionDecisionReason"], f"guard blanked a program that can run a command: {starter}"


@pytest.mark.parametrize("command", _TEXT_ONLY)
def test_text_that_runs_nothing_is_no_call(command):
    for agent in (None, "a-worker"):
        assert _decide(command, agent=agent) is None, f"guard refused text that runs nothing ({agent or 'main session'}): {command!r}"


@pytest.mark.parametrize(("command", "agent", "reason"), _CALLS_BESIDE_TEXT)
def test_a_call_beside_text_is_still_a_call(command, agent, reason):
    decision = _decide(command, agent=agent)
    assert decision is not None, f"guard permitted a call beside text: {command!r}"
    assert reason in decision["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(("command", "bare"), [
    ('grep -n "a\\|b" f', "grep x x x"),
    ("uv run --offline python -c 'print(1)'", "uv run --offline python -c x"),
    ("A=1 python3 -W error -c \"print(1)\" 2>&1 | head -3", "A=1 python3 -W error -c x 2>&1 | head x"),
    ("python3 - <<'EOF'\nA\nB\nEOF", "python3 - <<'EOF'\nx\nEOF"),
    ("python3 - <<-EOF\n\tA\n\tEOF\nls d", "python3 - <<-EOF\nx\n\tEOF\nls x"),
    ("cat f | head -2 # a | b", "cat f | head x # a | b"),
    ("python3 -m pytest -k 'a|b'", "python3 -m pytest -k 'a|b'"),
    ("python3 scripts/govlog.py list", "python3 scripts/govlog.py list"),
    ("cat <<EOF\nA\nEOF", "cat <<EOF\nA\nEOF"),
    ('echo "a | b"', 'echo "a | b"'),
    ("rg -n 'a|b' d", "rg x x x"),
    ("git -C d log --grep 'a|b'", "git -C d log x x"),
    ("git --no-pager grep -n 'a' -- d", "git --no-pager grep x x x x"),
    ("timeout 5 grep -n 'a|b' f", "timeout 5 grep x x x"),
    ("env A=1 grep -n 'a|b' f", "env A=1 grep x x x"),
    ("command grep 'a|b' f", "command grep x x"),
    ("python3 -c 'print(1)' | head -2", "python3 -c x | head x"),
], ids=lambda value: value[:24] if isinstance(value, str) else None)
def test_bare_text_blanks_what_runs_none(command, bare):
    assert tracker_guard.bare_text(command) == bare


@pytest.mark.parametrize("command", [
    'grep "$(ls)" f', 'grep "`ls`" f', "grep 'unclosed f", 'grep "unclosed f', "grep $'a\\'b' f", "grep a <(ls)",
    "python3 -c 'print(1)' | bash", "grep a f | xargs rm", "grep a f |& sh", "python3 - <<EOF\n`ls`\nEOF",
    "cat f | python3 -", "python3 -c 'print(1)' | (bash)", "python3 -c 'print(1)' |& ( sh )", "python3 - <<'EOF' | (sh)\nx\nEOF",
    "python3 -c 'import os; os.system(1)'", "python3 - <<'EOF'\nimport subprocess\nEOF", "python3 -c 'print(1)' | python3 -c 'import os; os.system(input())'",
    "rg --pre x a f", "git grep -O x a", "env -u grep sh -c x",
], ids=lambda value: value[:24])
def test_what_it_cannot_read_is_read_whole(command):
    assert tracker_guard.bare_text(command) == command


def test_the_lexer_never_raises_or_grows():
    """Whatever shell text it is given the lexer answers (a guard that raises refuses every command that trips it), and blanking only shortens."""
    import random

    rng = random.Random(7)
    pieces = ["grep", "python3", "-c", "-", "<<", "'", '"', "$(", "`", "|", "&", ";", "\n", " ", "\\", "#", "EOF", "x", "<", ">", "(", ")", "2", "<<<", "&>", "{", "}", "uv run", "rg", "git log", "timeout 5", "env", "os.system", "|&"]
    for _ in range(3000):
        command = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
        assert len(tracker_guard.bare_text(command)) <= len(command) + 1, command


# Raw `git commit` is refused to every agent, as a raw push is: the doors commit inside their own process.
_COMMITS = ["git commit -m x", "git commit", "git -C . commit --amend", "cd x && git commit -m y", "git -c user.name=x commit -m y", 'echo done; "git" commit']
_NOT_COMMITS = ["git commit-tree HEAD^{tree}", "git commit-graph write", "git log --grep commit", "echo git commit", 'grep -n "x; git commit" f',
                "python3 - <<'EOF'\ngit commit -m x\nEOF", "git status"]


@pytest.mark.parametrize("command", _COMMITS)
def test_a_raw_commit_is_denied(command):
    for agent in (None, "a-worker"):
        decision = _decide(command, agent=agent)
        assert decision is not None and "git commit is refused for every agent" in decision["hookSpecificOutput"]["permissionDecisionReason"], command


@pytest.mark.parametrize("command", _NOT_COMMITS)
def test_what_is_not_a_commit_passes(command):
    assert _decide(command) is None and _decide(command, agent="a-worker") is None, command


# One command per pattern test in the guard, the agent that makes it a denial and the reason it must give:
# the delete guard refuses some of these commands too, so only the reason tells which test fired.
_WORKERS_DENIED = "Workers write no GitHub"
_EVERY_PATTERN = [
    ("gh issue close 5", None, "scripts/tracker.sh"),
    ("gh pr create --fill", None, "pr-open.sh"),
    ("gh pr merge 7 --squash", None, "pr-land.sh"),
    ("gh pr comment 7 --body x", None, _NO_COMMENTS),
    ("gh pr close 7 --comment x", None, _NONE_POSTED),
    ("gh pr edit 7 --body x", None, "pr-open.sh"),
    ("gh api repos/o/r/issues -f title=x", None, "allow-listed for reads only"),
    ("git push origin main", None, "Agents never push raw"),
    ("scripts/pr-open.sh 1", "a-worker", _WORKERS_DENIED),
    ("bash -s -- 1 < scripts/pr-open.sh", "a-worker", _WORKERS_DENIED),
    ("cat scripts/pr-open.sh | bash", "a-worker", _WORKERS_DENIED),
    ("python3 scripts/pr_open.py 1", "a-worker", _WORKERS_DENIED),
    ("python -m pr_land 7", "a-worker", _WORKERS_DENIED),
    ("python - < scripts/tracker.py", "a-worker", _WORKERS_DENIED),
    ("cat scripts/pr_land.py | python3", "a-worker", _WORKERS_DENIED),
    # The gh and git rules bind every session: the quoted forms too, the governor's and a worker's alike.
    ('"git" push origin main', None, "Agents never push raw"),
    ('"gh" pr merge 7 --squash', None, "pr-land.sh"),
    ('"gh" issue create --title x', None, "scripts/tracker.sh"),
    ('"git" push origin main', "a-worker", "Agents never push raw"),
    ('"gh" pr create --fill', "a-worker", "pr-open.sh"),
]


@pytest.mark.parametrize("size", [100_000, 200_000])
@pytest.mark.parametrize(("command", "agent", "reason"), _EVERY_PATTERN)
def test_a_long_comment_hides_no_denial(command, agent, reason, size):
    """A guarded command followed by comment lines is still denied: the patterns read the whole command."""
    comment = "\n".join(["# " + "x" * 58] * (size // 60))
    decision = _decide(f"{command}\n{comment}", agent=agent)
    assert decision is not None, f"{len(comment)} characters of comment let through: {command}"
    assert reason in decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_long_comment_denies_nothing_alone():
    assert _decide("git status\n" + "\n".join(["# " + "x" * 58] * 3000), agent="a-worker") is None


def test_guard_is_wired_into_settings():
    """The script only guards anything if settings.json actually calls it."""
    settings = json.loads((_REPO_ROOT / ".claude" / "settings.json").read_text())
    commands = [
        hook["command"]
        for entry in settings["hooks"]["PreToolUse"]
        if entry.get("matcher") == "Bash"
        for hook in entry["hooks"]
    ]
    assert any("tracker-guard.sh" in c for c in commands), (
        "scripts/tracker-guard.sh is not wired into .claude/settings.json's "
        "PreToolUse Bash hooks — the guard would never run."
    )


# --- a subagent deletes or moves only inside its worktree or its own scratch folder (scripts/path_guard.py) ---
# A throwaway Loom: a main checkout with a linked worktree u1, a scratchpad (its own folder there is `u1`, named
# for the worktree) and an outside directory, a symlink in the worktree that leads outside, and a symlink to the
# worktree. {wt} {main} {scratch} {outside} {tmp} stand for them in the cases.


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    root = tmp_path_factory.mktemp("world").resolve()
    main, scratch, outside = root / "main", root / "scratch", root / "outside"
    for path in (main, scratch, outside):
        path.mkdir()
    for argv in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"]):
        subprocess.run(["git", "-C", str(main), *argv], check=True, capture_output=True)
    (main / "src").mkdir()
    (main / "src" / "x.py").write_text("x\n")
    for argv in (["add", "."], ["commit", "-q", "-m", "init"], ["worktree", "add", "-q", "-b", "u1", ".claude/worktrees/u1"]):
        subprocess.run(["git", "-C", str(main), *argv], check=True, capture_output=True)
    wt = main / ".claude" / "worktrees" / "u1"
    (wt / "sub").mkdir()
    (outside / "keep.txt").write_text("keep\n")
    (wt / "link").symlink_to(outside)
    (root / "wtlink").symlink_to(wt)
    return SimpleNamespace(tmp=root, main=main, wt=wt, scratch=scratch, outside=outside)


def _words(world, command: str) -> str:
    return command.format(**vars(world))


# A subagent in the worktree may not reach any of these; each case says what it is.
_OUTSIDE = [
    ("main checkout", "rm -rf {main}/src"),
    ("relative escape", "rm -rf ../../../src"),
    ("outside dir", "rm -f {outside}/keep.txt"),
    ("a glob outside", "rm {outside}/*.txt"),
    ("a glob's whole directory", "rm -rf {outside}/*"),
    ("rmdir", "rmdir {outside}"),
    ("unlink", "unlink {outside}/keep.txt"),
    ("the worktree itself", "rm -rf ."),
    ("the scratchpad itself", "rm -rf {scratch}"),
    ("the shared scratchpad", "rm -rf {scratch}/x"),
    ("the shared scratchpad's children", "rm -rf {scratch}/*"),
    ("another agent's folder", "rm -rf {scratch}/other/x"),
    ("the own folder itself", "rm -rf {scratch}/u1"),
    ("a move out", "mv a {outside}/a"),
    ("a move in from outside", "mv {outside}/keep.txt x"),
    ("a move with -t", "mv -t {outside} a"),
    ("a move to a target directory", "mv a --target-directory={outside}"),
    ("git clean elsewhere", "git -C {main} clean -fdx"),
    ("git clean with an outside pathspec", "git clean -fd {outside}"),
    ("find -delete outside", "find {outside} -name '*.txt' -delete"),
    ("find -delete of the scratchpad", "find {scratch} -delete"),
    ("find -delete in another agent's folder", "find {scratch}/other -delete"),
    ("find -exec rm outside", "find {main} -exec rm {{}} ;"),
    ("find -exec rm + outside", "find {main}/src -exec rm {{}} +"),
    # A find that erases from the worktree's top level reaches its .git: refused by the fence, which says to report it.
    ("find -delete from the worktree's top level", "find . -name '*.pyc' -delete"),
    ("find -exec rm + from the worktree's top level", "find . -exec rm {{}} +"),
    ("xargs rm", "ls | xargs rm -f"),
    ("xargs with options", "git ls-files | xargs -n 1 rm"),
    ("cd out, then rm", "cd {outside} && rm -rf keep.txt"),
    ("cd up, then the worktree", "cd .. && rm -rf u1"),
    ("sudo", "sudo rm -rf {outside}/x"),
    ("env assignments", "FOO=1 env BAR=2 rm {outside}/x"),
    ("timeout", "timeout 5 rm {outside}/x"),
    ("nice", "nice -n 5 rm {outside}/x"),
    ("a path to rm", "/bin/rm {outside}/x"),
    ("a backslash", "\\rm {outside}/x"),
    ("command", "command rm {outside}/x"),
    ("bash -c", "bash -c 'rm {outside}/x'"),
    ("sh -c with double quotes", 'sh -c "rm -rf {main}/src"'),
    ("uv run bash -c", "uv run --offline bash -c 'rm {outside}/x'"),
    ("eval", "eval 'rm {outside}/x'"),
    ("a group", "( rm {outside}/x )"),
    ("after &&", "true && rm {outside}/x"),
    ("after ;", "echo hi; rm {outside}/x"),
    ("a command substitution", "echo $(rm {outside}/x)"),
    ("backticks", "echo `rm {outside}/x`"),
    ("a symlink in the worktree", "rm {wt}/link/keep.txt"),
    ("through a symlink's directory", "rm -rf {wt}/link/"),
    ("a variable", "rm -rf $HOME/x"),
    ("a command's output", 'rm "$(pwd)/.."'),
    ("quoting it cannot read", "rm 'unterminated"),
    # the forms the header claims to read (GD-1)
    ("a comment line before it", "# tidy up\nrm -rf {outside}/x"),
    ("a continuation", "rm -rf \\\n  {outside}/x"),
    ("a continuation inside the word", "rm -rf {outside}/k\\\neep.txt"),
    ("bash -lc", "bash -lc 'rm {outside}/x'"),
    ("sh -ec with double quotes", 'sh -ec "rm {outside}/x"'),
    ("bash -o pipefail -c", "bash -o pipefail -c 'rm {outside}/x'"),
    ("a substitution inside double quotes", 'echo "$(rm {outside}/x)"'),
    ("a nested substitution inside quotes", 'echo "a $(echo $(rm {outside}/x)) b"'),
    ("backticks inside double quotes", 'echo "`rm {outside}/x`"'),
    ("find -exec with its own operand", "find . -name x -exec rm -rf {outside}/x {{}} \\;"),
    ("find -exec mv out", "find . -exec mv {{}} {outside} +"),
    ("find -execdir through a wrapper", "find . -execdir sudo rm {outside}/x ;"),
    ("a mv onto a symlink that leads out", "mv a {wt}/link"),
    ("a mv -t a symlink that leads out", "mv -t {wt}/link a"),
    ("a script in a heredoc to a shell", "bash <<'EOF'\nrm {outside}/x\nEOF"),
    ("a script in a heredoc to sh -s", "sh -s <<EOF\nrm -rf {main}/src\nEOF"),
    ("a script piped into a shell", "echo 'rm {outside}/x' | bash"),
    ("a heredoc piped into a shell", "cat <<EOF | sh\nrm {outside}/x\nEOF"),
    ("a pattern before ..", "rm -rf ./*/../../keep"),
    ("a pattern before .. in a subdirectory", "rm -rf sub/*/../../../keep"),
    ("a cd into a symlink, then git clean", "cd link && git clean -fd"),
    ("a cd into a symlink with a slash, then git clean", "cd link/ && git clean -fd"),
    ("find -L that erases", "find -L . -delete"),
    ("find -L at a symlink", "find -L link -delete"),
    ("find -H at a symlink", "find -H link -delete"),
    ("find at a symlink with a slash", "find link/ -delete"),
    ("a quoted verb", "r''m {outside}/x"),
    ("a verb in double quotes", '"rm" {outside}/x'),
    ("a backslash in the verb", "r\\m {outside}/x"),
    # named for the maintainer in GD-1, cheap to read
    ("a process substitution", "cat <(rm {outside}/x)"),
    ("a process substitution that writes", "tee >(rm {outside}/x) < /dev/null"),
    ("xargs -a", "xargs -a list rm"),
    ("xargs -J", "xargs -J % rm %"),
    ("env -C", "env -C {outside} rm x"),
    ("env --chdir=", "env --chdir={outside} rm x"),
    ("env -S", 'env -S "rm {outside}/x"'),
    ("setsid", "setsid rm {outside}/x"),
    ("stdbuf", "stdbuf -o0 rm {outside}/x"),
    ("truncate", "truncate -s 0 {outside}/keep.txt"),
    ("a here-document in quotes does not hide the next line", 'echo "a <<EOF b"\nrm {outside}/x'),
    # the shell expands braces before it reads anything else, so a list can hide a path or the verb itself
    ("a brace list of absolute paths", "rm -rf {{{outside}/a,{outside}/b}}"),
    ("a brace list that climbs out", "rm -rf {{..,x}}/keep"),
    ("a brace list as the command", "{{rm,-rf,{outside}/x}}"),
    ("a nested brace list", "rm {{a,{{b,{outside}/c}}}}"),
    ("a brace list among find's starts", "find {{sub,{outside}}} -delete"),
    ("a brace list in a mv destination", "mv a {{sub,{outside}}}/"),
    ("a brace list inside bash -c", "bash -c 'rm {{a,{outside}/b}}'"),
    ("a brace list that expands to too many words", "rm " + "{{a,b}}" * 9),
]
_INSIDE = [
    "rm -rf build", "rm -f a.txt b.txt", "rm -rf ./dist/*", "rm {wt}/x", "rm *.pyc", "rm -rf sub/dir", "rmdir sub",
    "mv a b", "mv a sub/", "mv {wt}/a {scratch}/u1/a", "mv -t sub a", "rm -rf {scratch}/u1/x", "rm -f {scratch}/u1/*",
    "git clean -fdx", "git clean -fd sub", "git -C {wt} clean -n", "git clean -fdx -e keep",
    "find src -name '*.pyc' -delete", "find sub -exec rm {{}} ;", "find {scratch}/u1/sub -delete", "find . -name x",
    "cd sub && rm x", "cd {scratch}/u1 && rm -rf y", "ls | xargs echo", "rm {wt}/link",  # the link itself, not its target
    "git status", "ls -la", "echo rm -rf /", "grep -rn rm src", "uv run --offline pytest -q", "gh pr view 1",
    "cat <<'EOF'\nit's here: rm -rf /\nEOF",
    # reading more must not refuse what is only text, or only inside
    "# rm -rf {outside}\nls", "echo 'rm -rf {outside}'  # rm -rf {outside}", "echo \"$(ls)\" \"`pwd`\"",
    "echo 'it is $(rm {outside}/x)'", "bash -lc 'rm build'", "bash script.sh", "bash -c 'ls' arg",
    "find . -name x -exec grep -l y {{}} +", "find link -name x", "find -P . -name x",
    "cd link/.. && rm -rf x",  # the shell takes `..` against the link's own place, so it stays in the worktree
    "mv a sub", "mv a b sub", "mv -t sub a b", "xargs echo", "env FOO=1 env -C sub rm x", "cat <(ls)",
    "cat <<EOF\nrm -rf {outside}\nEOF", "cat <<EOF > notes.txt\nrm -rf {outside}\nEOF",
    "rm -rf {{build,dist}}", "rm -f a{{1,2}}.txt sub/{{x,y}}", "rm -f x{{1..3}}", "mv {{a,b}} sub/", "git clean -fd {{sub,build}}",
    "echo {{/abs/a,/abs/b}}", "rm {{}}", "{{ echo a,b; rm build; }}", "{{rm,-rf,build}}", "ls {{a,b}}",
    "echo 'a' \\\n  && rm x", "bash -c 'rm sub/x; ls'", "truncate -s 0 sub/x", "timeout 5 rm -f x", "echo hi #rm {outside}/x",    "echo hi # ; rm -rf {outside}/x", "ls # && rm -rf {outside}", "bash <<'EOF'\nls -la\nEOF", "sh -s <<EOF\nrm build\nEOF",
]
# What the header names as unseen: allowed, and said so. (command, the words the header must hold for it)
_UNSEEN = [
    ("python3 -c \"import shutil; shutil.rmtree('{outside}')\"", "a program that deletes by itself (python, perl,"),
    ("rsync -a --delete {scratch}/ {outside}/", "rsync --delete"),
    ("cp -f a {outside}/keep.txt", "cp -f"), ("install -m 644 a {outside}/keep.txt", "install"),
    ("ln -f a {outside}/keep.txt", "ln -f"),
    ("echo x > {outside}/keep.txt", "a redirect's target"), ("echo x | tee {outside}/keep.txt", "`tee`"),
    ("dd if=/dev/null of={outside}/keep.txt", "`dd of=`"), ("sed -i s/a/b/ {outside}/keep.txt", "`sed -i`"),
    ("git -C {main} reset --hard", "`git reset --hard`"), ("git -C {main} checkout -- .", "`git checkout --`"),
    ("git -C {main} worktree remove {wt}", "`git worktree remove`"),
    ("bash {outside}/script.sh", "a script file's own contents"), ("source {outside}/script.sh", "`source`"),
    ("bash <<< 'rm {outside}/x'", "a here-string given to a shell"),
]


@pytest.fixture
def scratch_env(world, monkeypatch):
    monkeypatch.setenv("LOOM_GUARD_SCRATCH", str(world.scratch))


@pytest.mark.parametrize(("what", "command"), _OUTSIDE, ids=[c[0] for c in _OUTSIDE])
def test_a_subagent_cannot_reach_outside(world, scratch_env, what, command):
    found = path_guard.refusals(_words(world, command), str(world.wt))
    assert found and "Report what has to go" in found[0], f"permitted: {command}"


@pytest.mark.parametrize("command", _INSIDE)
def test_a_subagent_may_work_inside(world, scratch_env, command):
    assert path_guard.refusals(_words(world, command), str(world.wt)) == [], command


@pytest.mark.parametrize(("command", "named"), _UNSEEN, ids=[c[0].split()[0] + str(i) for i, c in enumerate(_UNSEEN)])
def test_what_it_cannot_see_is_named(world, scratch_env, command, named):
    assert path_guard.refusals(_words(world, command), str(world.wt)) == []
    header = " ".join((_REPO_ROOT / "scripts" / "path_guard.py").read_text(encoding="utf-8").split("\nimport functools")[0].split())
    assert named in header, f"path_guard.py's header does not name what lets {command!r} through"
    assert "a seatbelt" in header and "the operating system's sandbox" in header  # and says what it is for



@pytest.mark.parametrize(("word", "expanded"), [
    ("a", ["a"]), ("{a,b}", ["a", "b"]), ("x{a,b}y", ["xay", "xby"]), ("{a,{b,c}}", ["a", "b", "c"]),
    ("{a,b}{c,d}", ["ac", "ad", "bc", "bd"]), ("{/p/a,/p/b}", ["/p/a", "/p/b"]), ("{rm,-rf,/x}", ["rm", "-rf", "/x"]),
    ("{a}", ["{a}"]), ("{}", ["{}"]), ("${a,b}", ["${a,b}"]), ("{a b,c}", ["{a b,c}"]), ("{a,b", ["{a,b"]), ("a}", ["a}"]),
    ("{1..3}", ["0"]), ("x{a..c}y", ["x0y"]), ("{1..9..2}", ["0"]), ("{a,b}{}", ["a{}", "b{}"]), ("{..}", ["{..}"]),
])
def test_braces_expand_as_the_shell_does(word, expanded):
    assert path_guard.braces(word) == expanded


def test_a_huge_brace_list_is_unreadable():
    assert len(path_guard.braces("{a,b}" * 8)) == 256
    with pytest.raises(path_guard.Unreadable, match="more than 256 words"):
        path_guard.braces("{a,b}" * 9)
    assert "more than 256 words" in " ".join(path_guard.refusals("rm " + "{a,b}" * 9, "/"))


def test_the_main_checkout_is_no_workspace(world, scratch_env):
    """A subagent whose cwd is the main checkout has no worktree and no folder of its own: nothing is its to delete."""
    assert path_guard.refusals("rm -f src/x.py", str(world.main))
    assert path_guard.refusals("git clean -fdx", str(world.main))
    assert path_guard.refusals(f"rm -f {world.scratch}/x", str(world.main))
    assert path_guard.refusals(f"rm -f {world.scratch}/u1/x", str(world.main))
    assert "no worktree: the main checkout is no subagent's" in path_guard.refusals("rm x", str(world.main))[0]


def test_a_symlinked_worktree_is_one(world, scratch_env):
    link = str(world.tmp / "wtlink")
    assert path_guard.refusals("rm -f a.txt", link) == []  # inside, reached through the link
    assert path_guard.refusals("rm -rf ..", link)  # `..` is the real parent, not the link's
    assert path_guard.refusals(f"rm -rf {world.tmp}/wtlink/../../../src", link)
    assert path_guard.refusals("rm -rf link/", link)  # a link inside it that leads out


def test_scratch_is_the_own_folder(world, tmp_path, monkeypatch):
    """With no override the scratchpad is found from the session id under the temp roots, and nothing else in
    them (another session's pad, the shared temp directory itself) is the agent's to delete."""
    monkeypatch.delenv("LOOM_GUARD_SCRATCH", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    fake = tmp_path / "tmp-root"
    mine = fake / "claude-501" / "-proj" / "8d4e08a7-aed7-4a2b" / "scratchpad"
    theirs = fake / "claude-501" / "-proj" / "0000aaaa-bbbb-cccc" / "scratchpad"
    for pad in (mine / "u1", mine / "area" / "repo", theirs / "u1"):
        pad.mkdir(parents=True)
    monkeypatch.setattr(path_guard.tempfile, "tempdir", str(fake))
    assert path_guard.scratchpads("8d4e08a7-aed7-4a2b") == [str(mine.resolve())]
    assert path_guard.scratchpads("nonexistent-session") == [] and path_guard.scratchpads(None) == []
    assert path_guard.scratchpads("../../etc") == []  # an id is letters, digits and dashes
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "8d4e08a7-aed7-4a2b")
    assert path_guard.scratchpads(None) == [str(mine.resolve())]
    sid = "8d4e08a7-aed7-4a2b"
    # a worktree agent: the folder named for the worktree
    assert path_guard.refusals(f"rm -rf {mine}/u1/x", str(world.wt), sid) == []
    for command in (f"rm -rf {mine}/x", f"rm -rf {mine}/area/x", f"rm -rf {theirs}/u1/x", f"rm -rf {fake}/x",
                    f"rm -rf {mine}", "rm -rf /tmp/shared", "rm -rf /private/tmp/shared"):
        assert path_guard.refusals(command, str(world.wt), sid), command
    # an agent working in a clone inside the scratchpad: the first folder below the pad
    here = str(mine / "area" / "repo")
    assert path_guard.refusals("rm -rf x ../y", here, sid) == []
    for command in (f"rm -rf {mine}/u1/x", f"rm -rf {mine}/area", "rm -rf ../../y", f"rm -rf {theirs}/u1/x"):
        assert path_guard.refusals(command, here, sid), command
    # no session id, no scratch: only the worktree is the agent's
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert path_guard.refusals(f"rm -rf {mine}/u1/x", str(world.wt)) and path_guard.refusals("rm -rf build", str(world.wt)) == []
    assert "none: no scratchpad folder is known" in path_guard.refusals(f"rm -rf {mine}/u1/x", str(world.wt))[0]


def _payload(command: str, cwd: Path, agent: str | None = "a-worker") -> dict:
    return {"tool_input": {"command": command}, "cwd": str(cwd), **({"agent_id": agent} if agent is not None else {})}


def _guard_in(payload: dict) -> dict | None:
    return _answer(payload)


def test_the_guard_refuses_a_subagents_rm(world, scratch_env):
    decision = _guard_in(_payload(f"rm -rf {world.main}/src", world.wt))
    output = decision["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny" and "its own worktree or its own scratch folder" in output["permissionDecisionReason"]
    assert str(world.main / "src") in output["permissionDecisionReason"]
    assert str(world.scratch / "u1") in output["permissionDecisionReason"]  # its own folder, not the whole scratchpad
    for command in ("mv ../../../src/x.py x", "git -C ../../.. clean -fd", "find ../../.. -name x -delete", "ls | xargs rm",
                    "r''m -rf ../../../src", "bash -lc 'rm -rf ../../../src'", "# note\nrm -rf ../../../src"):
        assert _guard_in(_payload(command, world.wt)) is not None, command


def test_a_subagent_may_clean_its_own(world, scratch_env):
    for command in ("rm -rf build", f"rm -f {world.scratch}/u1/x", "git clean -fdx", "git status", "ls | wc -l"):
        assert _guard_in(_payload(command, world.wt)) is None, command
    assert _guard_in(_payload(f"rm -f {world.scratch}/x", world.wt)) is not None  # the shared scratchpad is not its own


def test_the_main_session_is_not_held_by_it(world, scratch_env):
    assert _guard_in(_payload(f"rm -rf {world.outside}/x", world.main, agent=None)) is None
    assert _guard_in(_payload(f"rm -rf {world.outside}/x", world.main, agent="")) is None


# --- a broken guard is loud, and the guard holds no verb list of its own (GD-1) ---------------------------------------


def _run(argv: list, payload: dict | str, **kwargs) -> subprocess.CompletedProcess:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(argv, input=text, capture_output=True, text=True, **kwargs)


def _guard_copy(tmp_path: Path, path_guard_source: str | None) -> Path:
    """tracker-guard.sh and tracker_guard.py beside a path_guard.py of our choosing (or none), as the hook runs them."""
    folder = tmp_path / "scripts"
    folder.mkdir()
    for name in ("tracker-guard.sh", "tracker_guard.py"):
        (folder / name).write_text((_REPO_ROOT / "scripts" / name).read_text(encoding="utf-8"), encoding="utf-8")
    if path_guard_source is not None:
        (folder / "path_guard.py").write_text(path_guard_source, encoding="utf-8")
    return folder / "tracker-guard.sh"


@pytest.mark.parametrize(("source", "said"), [
    ("import sys\nsys.stderr.write('boom in the reader')\nsys.exit(7)\n", "SystemExit: 7"),
    ("raise RuntimeError('a bug')\n", "RuntimeError: a bug"),
    (None, "No module named 'path_guard'"),
], ids=["a failing script", "a crash", "a missing script"])
def test_broken_guard_refuses_loudly(tmp_path, source, said):
    guard = _guard_copy(tmp_path, source)
    done = _run(["bash", str(guard)], _payload("ls", tmp_path))
    assert done.returncode == 0, done.stderr
    output = json.loads(done.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "The delete guard is broken" in output["permissionDecisionReason"] and said in output["permissionDecisionReason"]
    assert "Report it to the governor" in output["permissionDecisionReason"]
    main = _run(["bash", str(guard)], _payload("ls", tmp_path, agent=None))
    assert main.returncode == 0 and main.stdout == ""  # the main session is not held by it, working or not


def test_a_missing_tmpdir_is_no_obstacle(tmp_path, world, scratch_env):
    """The guard makes no temp file (the reader's stderr is caught in process), so a TMPDIR that is not there changes
    nothing: a subagent's `ls` passes and its `rm` outside is refused for the usual reason."""
    missing = tmp_path / "no-such-dir"
    env = {**os.environ, "TMPDIR": str(missing)}
    done = _run(["bash", str(_GUARD)], _payload("ls", world.wt), env=env)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    done = _run(["bash", str(_GUARD)], _payload(f"rm -f {world.outside}/keep.txt", world.wt), env=env)
    assert "its own worktree or its own scratch folder" in json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert not missing.exists()


def test_unreadable_payload_fails():
    done = subprocess.run([sys.executable, str(_REPO_ROOT / "scripts" / "path_guard.py")], input="not json",
                          capture_output=True, text=True)
    assert done.returncode == 2 and "JSONDecodeError" in done.stderr and done.stdout == ""


def test_shell_holds_no_verb_list():
    """The verbs a subagent may not point outside are path_guard.py's alone: a second list in the shell was the
    precheck that skipped what the reader reads (`r''m`). The guard names none, and neither does its wrapper."""
    source = (_REPO_ROOT / "scripts" / "tracker_guard.py").read_text(encoding="utf-8")
    assert "path_guard" in source and "path_guard" not in _GUARD.read_text(encoding="utf-8")
    for text in (source, _GUARD.read_text(encoding="utf-8")):
        for verb in ("rm", "rmdir", "unlink", "shred", "truncate", "mv", "xargs", "clean"):
            assert not re.search(rf"[|(]{verb}[|)]", text), verb  # no alternation of verbs
        for verb in ("rmdir", "unlink", "shred", "truncate"):
            assert verb not in text, verb


def test_no_git_for_a_harmless_command(world, scratch_env, monkeypatch):
    """Every subagent Bash call runs the reader: one that deletes nothing must not start a git process, and one
    that does looks the worktree up once however many operands it names."""
    asked = []

    def counted(cwd):
        asked.append(cwd)
        return str(world.wt)

    monkeypatch.setattr(path_guard, "worktree_of", counted)
    assert path_guard.refusals("ls -la | wc -l; echo hi", str(world.wt)) == [] and asked == []
    assert path_guard.refusals("rm a b c sub/d", str(world.wt)) == [] and len(asked) == 1


# --- the guard in process: what it reads, what it does when it cannot read ----------------------------------------------
# What the bash guard answered (the reason's door, or None for a command it let through) for a flag's value, a quoted string with
# a space, a bare dash, a number, and for long runs of them: a backtracking engine reads each such run once or takes exponential time.
_RUNS = [
    ("sudo -u gh pr merge 1", None, "pr-land.sh"),
    ("sudo -u -v gh pr merge 1", None, "pr-land.sh"),
    ("sudo -n 5 -u x gh pr merge 1", None, "pr-land.sh"),
    ("sudo -a x -b y gh pr merge 1", None, "pr-land.sh"),
    ("sudo -a x y gh pr merge 1", None, None),
    ("sudo 5 gh pr merge 1", None, "pr-land.sh"),
    ("sudo 5 x gh pr merge 1", None, None),
    ("sudo - gh pr merge 1", None, None),
    ("sudo -- gh pr merge 1", None, "pr-land.sh"),
    ("env -i -- gh pr merge 1", None, "pr-land.sh"),
    ("env -C -x gh pr merge 1", None, "pr-land.sh"),
    ('env -C "-x y" gh pr merge 1', None, "pr-land.sh"),
    ("timeout 5 -s KILL gh pr merge 1", None, "pr-land.sh"),
    ("sudo -a 'b c' gh pr merge 1", None, "pr-land.sh"),
    ("sudo -a 'b c gh pr merge 1' ls", None, None),  # the quoted string is one value
    ('FOO="a gh pr merge 1" ls', None, "pr-land.sh"),  # the shell reads one assignment, the guard reads command words
    ('a="b c" gh issue close 1', None, "tracker.sh"),
    ("""A=1 B='2 3' C="4 5" git push""", None, "Agents never push raw"),
    ('git -c "a b" push', None, "Agents never push raw"),
    ('git -c "-a b" push', None, "Agents never push raw"),
    ('git -c "-a b" status', None, None),
    ("sudo" + " -a" * 40 + " gh pr merge 1", None, "pr-land.sh"),
    ("sudo" + " -a 'b'" * 30 + " gh pr merge 1", None, "pr-land.sh"),
    ("a='b' " * 30 + "gh pr merge 1", None, "pr-land.sh"),
    ("env" + " -u x" * 30 + " git push", None, "Agents never push raw"),
    ("git" + " -c a=b" * 30 + " status", None, None),
    ("timeout" + " -n 5" * 30 + " ls", None, None),
    ("python3" + " -u" * 30 + " -m tracker", "a-worker", _WORKERS_DENIED),
    ("python3" + " -W e" * 30 + " -m tracker", "a-worker", _WORKERS_DENIED),
]


@pytest.mark.parametrize(("command", "agent", "door"), _RUNS, ids=[c[0][:60] for c in _RUNS])
def test_runs_of_options_read_as_before(monkeypatch, command, agent, door):
    monkeypatch.setattr(tracker_guard, "DEADLINE", 3)  # a run read in exponential time would be refused, not slow
    decision = _decide(command, agent)
    if door is None:
        assert decision is None, command
    else:
        assert door in decision["hookSpecificOutput"]["permissionDecisionReason"], command


def test_a_slow_command_is_refused(monkeypatch):
    """A command built to make a backtracking engine take exponential time is refused at the deadline, not left to hang."""
    monkeypatch.setattr(tracker_guard, "DEADLINE", 0.3)
    started = time.monotonic()
    reason = _decide('time "' * 40 + "x")["hookSpecificOutput"]["permissionDecisionReason"]
    assert "The tracker guard is broken" in reason and "TimeoutError" in reason
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(("command", "denied"), [
    (5, False), (True, False), (None, False), (False, False), ("\n", False), (["git push"], True), ("git\0 push", True),
    ("git push\n\n", True), ("\0", False),
], ids=["a number", "true", "null", "false", "a newline", "a list", "a NUL inside", "trailing newlines", "only a NUL"])
def test_the_command_is_read_as_jq_did(command, denied):
    """The bash guard took the command from `jq -r`, in a shell variable: a string as it is, null and false as nothing,
    anything else as JSON text; no NUL byte, no trailing newline."""
    assert (_answer({"tool_input": {"command": command}}) is not None) == denied


@pytest.mark.parametrize(("agent", "worker"), [
    (None, False), ("", False), (False, False), ("a-worker", True), (0, True), (True, True), ([], True), ({}, True), ("é", True),
], ids=["absent", "empty", "false", "a name", "zero", "true", "a list", "an object", "unicode"])
def test_agent_id_is_read_as_jq_did(agent, worker):
    payload = {"tool_input": {"command": "scripts/pr-open.sh 1"}, "cwd": str(_REPO_ROOT), **({} if agent is None else {"agent_id": agent})}
    assert (_answer(payload) is not None) == worker


def test_an_exception_in_the_guard_refuses(monkeypatch):
    def broken(text):
        raise RuntimeError("a bug")

    monkeypatch.setattr(tracker_guard, "verdict", broken)
    reason = _decide("ls")["hookSpecificOutput"]["permissionDecisionReason"]
    assert "The tracker guard is broken" in reason and "RuntimeError: a bug" in reason and "Report it to the governor" in reason


@pytest.mark.parametrize("text", ["not json", "[1]", "null", '{"tool_input": "x"}', '{"tool_input": {"command": "ls"}'],
                         ids=["not json", "a list", "null", "a string tool_input", "cut short"])
def test_an_unreadable_payload_refuses(text):
    """A payload the guard cannot read is refused, not let through: the bash guard died on it with a status that blocks nothing."""
    status, out = tracker_guard.main(text)
    assert status == 0 and "The tracker guard is broken" in json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("text", ["", " ", "\n", "{}", '{"tool_input": null}', '{"tool_input": {}}'], ids=["empty", "a space", "a newline", "{}", "no tool", "no command"])
def test_no_command_is_permitted(text):
    assert tracker_guard.main(text) == (0, "")


def test_the_guard_restores_the_alarm():
    import signal

    before = signal.getsignal(signal.SIGALRM)
    _decide("git status")
    assert signal.getsignal(signal.SIGALRM) is before and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


# --- the process boundary: the wrapper as the hook runs it, the payload on standard input, a guard that cannot start --------------


def test_the_wrapper_is_thin():
    text = _GUARD.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert len(text.splitlines()) < 40
    assert 'python3 "$(dirname "$0")/tracker_guard.py"' in code
    assert not re.search(r"\b(jq|grep|sed|awk)\b|\[\[:space:\]\]|has\(\)|qlit", code)  # the decisions are Python's


def test_the_wrapper_runs_as_the_hook_does(tmp_path):
    """The settings.json command itself, from another directory, with CLAUDE_PROJECT_DIR set as Claude Code sets it: the project
    directory finds the script, and the payload is read from standard input."""
    settings = json.loads((_REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    command = next(h["command"] for e in settings["hooks"]["PreToolUse"] if e.get("matcher") == "Bash" for h in e["hooks"]
                   if "tracker-guard.sh" in h["command"])
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(_REPO_ROOT)}
    denied = _run(["sh", "-c", command], {"tool_input": {"command": "git push origin main"}}, env=env, cwd=tmp_path)
    assert denied.returncode == 0 and denied.stderr == ""
    assert "Agents never push raw" in json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    allowed = _run(["sh", "-c", command], {"tool_input": {"command": "git status"}}, env=env, cwd=tmp_path)
    assert (allowed.returncode, allowed.stdout, allowed.stderr) == (0, "", "")


@pytest.mark.parametrize("locale", ["C", "en_US.UTF-8"])
def test_the_payload_is_read_from_stdin(locale):
    """The module run as a script reads standard input as UTF-8 bytes whatever the locale, and answers in ASCII."""
    script = str(_REPO_ROOT / "scripts" / "tracker_guard.py")
    env = {**os.environ, "LC_ALL": locale}
    done = subprocess.run([sys.executable, script], input=json.dumps({"tool_input": {"command": "echo é中; git push"}}).encode(),
                          capture_output=True, env=env)
    assert done.returncode == 0 and done.stderr == b"" and done.stdout.isascii()
    assert "Agents never push raw" in json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    quiet = subprocess.run([sys.executable, script], input=b"", capture_output=True, env=env)
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, b"", b"")


@pytest.mark.parametrize("how", ["no python3", "no script", "a crash", "a bad exit"])
def test_a_guard_that_cannot_answer_refuses(tmp_path, how):
    """A hook that exits non-zero blocks nothing, so when the guard cannot start or dies, the wrapper says no itself."""
    folder = tmp_path / "scripts"
    folder.mkdir()
    (folder / "tracker-guard.sh").write_text(_GUARD.read_text(encoding="utf-8"), encoding="utf-8")
    env = dict(os.environ)
    source = {"no python3": "", "no script": None, "a crash": "import no_such_module_x\n", "a bad exit": "raise SystemExit(3)\n"}[how]
    if source is not None:
        (folder / "tracker_guard.py").write_text(source, encoding="utf-8")
    if how == "no python3":
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin" / "dirname").symlink_to(shutil.which("dirname"))
        env["PATH"] = str(tmp_path / "bin")
    done = _run(["/bin/bash", str(folder / "tracker-guard.sh")], {"tool_input": {"command": "ls"}}, env=env)
    assert done.returncode == 0
    output = json.loads(done.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny" and "The tracker guard is broken (python3 exited " in output["permissionDecisionReason"]
    assert "Report it to the governor" in output["permissionDecisionReason"]
