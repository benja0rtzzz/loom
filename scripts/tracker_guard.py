"""tracker_guard -- the PreToolUse hook that keeps the doors the only way to the tracker (scripts/tracker-guard.sh starts it).
It reads the hook payload on stdin and denies a Bash command that writes the tracker without passing the issue contract: the bare tool is denied, the wrapper is not.
The wrapper's own `gh issue create` is invisible here: this inspects the Bash command string, and that call happens inside the script.
Raw `gh pr create|merge` are denied the same way; their doors are scripts/pr-open.sh and scripts/pr-land.sh. There are no comments (docs/protocols/module-routine.md, Issues and
bodies), so raw `gh pr comment|review`, the `--comment` of `gh pr close|reopen` and a body edit through `gh pr edit` are denied: a PR's text goes in its body, through the two PR doors.
Only the governor writes GitHub (docs/protocols/module-routine.md): a payload that carries `agent_id` is a subagent, and it is denied the three doors themselves (pr-open.sh, pr-land.sh,
tracker.sh, and the pr_open.py, pr_land.py and tracker.py they run); the main session keeps them. pr_door.py and tooling_map.py are libraries with no entry point: run, they write
nothing, so they are no door. No agent pushes raw, the governor included: the doors push inside their own process, which this hook never sees, and the maintainer pushes by hand.
Both rules read the command words of a simple command and catch the common and the accidental forms: a path, env assignments, a wrapper (env, timeout, nice, sudo, xargs, `uv run`,
a shell and its `-c`; for the Python doors also `python`, `python3`, and `-m` in any spelling (a name it cannot read is refused), a group, a background, `!`, a backslash or quotes round a
word, a door fed to a shell or to python. A copy of a door, `find -exec` or a program that calls a door (`python -c "import pr_land"`) is outside them. A command word built from a variable
or a substitution (`$X pr merge`) is outside them too: the OS sandbox is behind it, since gh runs unsandboxed only as a bare `gh` call. A worker's `python -m py_compile scripts/tracker.py`
is read as a call too (the module's value sits where the door would). The string match is crude on purpose: it also reads a heredoc, so an example command at the start of a line trips it,
as does prose with a boundary character (`;` `|` `&` a quote after `-c`) before "git push" (a `--body "... git push ..."`): keep such text in a file. A subagent's deletes and moves
are scripts/path_guard.py's, the one reader of delete verbs, run in process. A guard that is itself broken refuses the call and says so, never lets it through unread.
"""
from __future__ import annotations

import io
import json
import re
import signal
import sys
from contextlib import redirect_stderr, redirect_stdout

# A call is a command word where a command can start: after a boundary (a pipe, `&`, a subshell, a backtick, `$(`, a brace group), then env assignments and wrappers (each with its flags and
# values: `timeout 5`, `nice -n 5`, `sudo -u x`, `env -u X`, `xargs -n 1`, `uv run --offline`, a shell and its `-c "`), then optional quotes, a backslash and a path before the word, and quotes
# after it. A command named only as an argument (cat, grep, git add) is no call. The patterns are ERE ported one for one; the match is per line (grep read each line alone), and a space is what grep -E called
# [[:space:]] under UTF-8, the locale the hook and the tests run in: ASCII white space and the Unicode spaces, as the old guard read them (a C locale would have read the ASCII ones only).
SPACE = r" \t\r\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
SP, NSP, Q = f"[{SPACE}]", f"[^{SPACE}]", "[\"']"
LEAD, DIR, END, TAIL = r"(?:\$?[\"'\\])", rf"(?:{NSP}*/)?", r"(?:[^A-Za-z0-9_.-]|$)", rf"(?:{SP}|$)"
# grep -E found every parse at once; a backtracking engine retries them, so a run of flags, quoted values or assignments must have one parse each or it takes exponential time. A quoted string with a space in
# it is the one value that spans words; any other value is one word, matched once. A flag takes the next word as its value unless that word is itself a flag or a number, which the loop reads on its own
# (the same end, and the loop can still take a value after it).
QS = rf"(?:\"[^\"]*{SP}[^\"]*\"|'[^']*{SP}[^']*')"
ASSIGN = rf"[A-Za-z_][A-Za-z0-9_]*=(?:{QS}|{NSP}*)"
OPTS = rf"(?:{SP}+-{NSP}+(?:{SP}+(?:{QS}|(?!-{NSP})(?![0-9][0-9.]*[smhd]?{TAIL}){NSP}+))?|{SP}+[0-9][0-9.]*[smhd]?)*"
GIT_OPTIONS = rf"(?:{SP}+{Q}*-{NSP}+(?:{SP}+(?:{QS}|(?!{Q}*-{NSP}){NSP}+))?)*"


def lit(*words: str) -> str:
    """A literal word as the shell reads it with its quoting removed: a quote, a backslash or a `$` just before a quote may sit before, between and after the letters."""
    return "(?:" + "|".join("".join(LEAD + "*" + re.escape(c) for c in word) + LEAD + "*" for word in words) + ")"


def call_behind(words: str) -> str:
    """The pattern up to a command word `words` names: a boundary, then assignments and wrappers, then quotes and a backslash."""
    return (r"(?:^|&&|\|\||;|\||&|\(|`|\$\(|\{" + SP + ")" + SP + "*(?:(?:" + ASSIGN + r"|\\?" + Q + "*" + DIR + words + Q + "*" + OPTS + ")" + SP + "+" + Q + r"?)*\\?" + Q + "*")


WORDS = "(?:" + lit("command", "exec", "env", "nohup", "time", "timeout", "nice", "sudo", "doas", "eval", "xargs", "source", ".", "bash", "sh", "zsh", "dash", "ksh", "then", "do", "else",
                    "elif", "if", "while", "until", "!") + "|" + lit("uv") + SP + "+" + lit("run") + ")"
PYTHON = lit("python") + "[0-9.]*"
CALL = call_behind(WORDS)
GH = CALL + DIR + lit("gh") + SP + "+"
GH_PR, GH_ISSUE, GH_API = GH + lit("pr") + SP + "+", GH + lit("issue") + SP + "+", GH + lit("api")
GIT_PUSH = CALL + DIR + lit("git") + GIT_OPTIONS + SP + "+" + lit("push", "send-pack") + END
DASH, SPEQ = lit("-"), f"[{SPACE}=]"
# `gh pr close|reopen` take `--comment`/`-c`, which posts a comment (the short flag may sit in a cluster, `-dc text`, or carry its value attached); `-b`/`-F` of `gh pr edit` take an attached
# value (`-bfoo`), so a short body flag matches whatever follows it and the long ones only as the whole flag. `gh api` writes by `-f`/`-F`/`--input` or by `--method`, a flag's value apart or attached.
CLOSE = GH_PR + lit("close", "reopen") + f"[^;&|]*{SP}(?:" + lit("--comment") + f"(?:{SPEQ}|$)|{DASH}(?:{Q}|[A-Za-z])*c)"
EDIT = GH_PR + lit("edit") + f"[^;&|]*{SP}(?:" + lit("--body", "--body-file") + f"(?:{SPEQ}|$)|{DASH}[bF])"
API_WRITE = lit("-X", "--method") + SPEQ + "*" + lit("POST", "PATCH", "PUT", "DELETE") + f"|(?:^|{SP}){DASH}[fF]|(?:^|{SP})" + lit("--field", "--raw-field", "--input") + f"(?:{SP}|=|$)"
# Each rule: the patterns that must all match somewhere in the command, each on a line of its own, and the reason to deny. The first rule that holds decides.
RULES = [
    ((GH_ISSUE + lit("create", "edit", "comment", "close", "reopen", "delete", "lock", "unlock", "pin", "unpin", "transfer", "develop") + TAIL,),
     "The tracker has one door: scripts/tracker.sh. Raw 'gh issue' writes bypass the tracker contract (the issue shape, the size and edit caps); there are no comments.\n"
     "  Run scripts/tracker.sh with no arguments for its usage; its header states the contract.\nReads (gh issue list|view|status) are not affected."),
    ((GH_PR + lit("create") + TAIL,),
     "PRs have one door: scripts/pr-open.sh. Raw 'gh pr create' bypasses the goal branch's one commit per unit and the generated PR body.\n"
     "  Run scripts/pr-open.sh with no arguments for its usage."),
    ((GH_PR + lit("merge") + TAIL,),
     "Landing has one door: scripts/pr-land.sh. Raw 'gh pr merge' bypasses the holds and flags, the suite and the recorded outcome.\n"
     "  Run scripts/pr-land.sh with no arguments for its usage."),
    ((GH_PR + lit("comment", "review") + TAIL,),
     "There are no comments: raw 'gh pr comment|review' is refused. A PR's text goes in its body, which scripts/pr-open.sh (--amend for a rework) and scripts/pr-land.sh write; "
     "evidence goes in scripts/govlog.py."),
    ((CLOSE,),
     "'gh pr close|reopen --comment' posts a comment, and there are none. Close or reopen without it; a PR's text goes in its body (scripts/pr-open.sh).\n"
     "Plain 'gh pr close' and 'gh pr reopen' are not affected."),
    ((EDIT,),
     "A PR body is generated and capped in edits: raw 'gh pr edit --body' bypasses both. scripts/pr-open.sh (--amend for a bounced PR) and scripts/pr-land.sh (the outcome) write it.\n"
     "Label edits (gh pr edit --add-label) are not affected."),
    ((GH_API + TAIL, API_WRITE),
     "'gh api' is allow-listed for reads only; this invocation writes (a method or field flag is present), and a GraphQL query is POST-shaped, so it counts even as a read. "
     "Tracker writes go through scripts/tracker.sh, and scripts/tracker.sh edits <number> reads a thread's edit history. For a non-tracker API write, hand the command to the maintainer."),
    ((GIT_PUSH,),
     "Agents never push raw: git push is refused for every agent, the governor included. The doors (scripts/pr-open.sh, scripts/pr-land.sh) push inside their own process; "
     "the maintainer pushes by hand in a terminal."),
]
# The doors, refused to a subagent: a door is a wrapper and the Python file it runs; `python -m` names that file as a module (`scripts.` too), after python's own flags (`-u`, `-W error`): a `-m`
# after another module's name (`python -m pytest -m tracker`) is no door. The module is read as the shell reads its word: `-m` attached or last in a flag cluster (`-mtracker`, `-Im`, `-OOm`),
# quoted (`"-m"`, `-m "tracker"`, `-m'tracker'`), with or without `scripts.`. A word the shell would expand, glob or split (`$X`, `` `x` ``, `{a,b}`, `tr"acker`) is unreadable: refused, fail closed.
DOOR = "(?:" + lit("pr-open", "pr-land", "tracker") + lit(".sh") + "|" + lit("pr_open", "pr_land", "tracker") + lit(".py") + ")"
INTERPRETER = "(?:" + lit("sh", "bash", "zsh", "dash", "ksh") + "|" + PYTHON + ")"
RUN_PYTHON = CALL + DIR + PYTHON + Q + "*" + rf"(?:{SP}+{Q}*-(?:{Q}|[A-Za-z])+{Q}*|{SP}+{Q}*-[WX]{Q}*{SP}+{NSP}+)*{SP}+{Q}*-(?:{Q}|[A-Za-z])*m(?:{Q}|{SP})*"
DOORS = [
    call_behind("(?:" + WORDS + "|" + PYTHON + ")") + DIR + DOOR + END,
    RUN_PYTHON + "(?:" + lit("scripts") + lit(".") + ")?" + lit("pr_open", "pr_land", "tracker") + Q + r"""*(?:[^A-Za-z0-9_."'-]|$)""",
    RUN_PYTHON + rf"[^{SPACE};&|<>()]*(?:[\]\[$`{{*?(\\]|[A-Za-z0-9_.]{Q}+[A-Za-z0-9_.])",
    r"(?:^|[^A-Za-z0-9_./-])" + INTERPRETER + f"(?:{SP}[^;&|]*)?<{SP}*" + DIR + DOOR + END,
    DOOR + END + r"[^;&|]*\|" + SP + "*" + Q + "*" + DIR + INTERPRETER + Q + "*" + TAIL,
]
DOORS_REASON = (
    "Workers write no GitHub: scripts/pr-open.sh, scripts/pr-land.sh and scripts/tracker.sh, and the pr_open.py, pr_land.py and tracker.py they run, are the governor's doors. "
    "Stage your change, write the commit message to a file, run the pre-publish checks and report; the governor publishes it (docs/protocols/module-routine.md, The unit flow).\n"
    "Reading a door (cat, grep, sed -n) is not affected."
)
RULES, DOORS = [([re.compile(p) for p in patterns], reason) for patterns, reason in RULES], [re.compile(p) for p in DOORS]


def jq(value: object) -> str:
    """What `jq -r '. // ""'` prints: a string as it is, null and false as nothing, any other value as its JSON text."""
    if isinstance(value, str):
        return value
    return "" if value is None or value is False else json.dumps(value, indent=2, ensure_ascii=False)


def fence(text: str) -> str:
    """The delete fence's answer for this payload (scripts/path_guard.py's main, run in process): its refusal or "". A fence that fails refuses the call, naming how."""
    out, err, stdin, status = io.StringIO(), io.StringIO(), sys.stdin, 2
    sys.stdin = io.StringIO(text)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            import path_guard

            status = path_guard.main()
    except BaseException as exc:  # a broken module may even exit: the call is refused all the same
        err.write(f"{type(exc).__name__}: {exc}\n")
    finally:
        sys.stdin = stdin
    if status:
        said = err.getvalue().encode()[:400].decode(errors="replace").replace("\n", " ")
        return (f"The delete guard is broken, so this command was not checked and is refused (scripts/path_guard.py exited {status}: {said or 'no message'}). "
                "Report it to the governor; the governor fixes the guard.")
    return out.getvalue().rstrip("\n")


def verdict(text: str) -> str:
    """Why this payload's command is refused, or "" when it is not."""
    if not text.strip(" \t\r\n"):
        return ""
    payload = json.loads(text)
    command = jq((payload.get("tool_input") or {}).get("command")).replace("\0", "").rstrip("\n")  # as bash held it
    lines = set(command.split("\n"))  # a rule holds if any line matches: a repeated line is read once

    def has(*patterns: re.Pattern) -> bool:
        return all(any(p.search(line) for line in lines) for p in patterns)

    if not command:
        return ""
    for patterns, reason in RULES:
        if has(*patterns):
            return reason
    if jq(payload.get("agent_id")):
        return DOORS_REASON if any(has(p) for p in DOORS) else fence(text)
    return ""


DEADLINE = 5.0  # seconds: a backtracking engine can take exponential time on a command built to do it; the call is refused rather than left to hang


def late(*_: object) -> None:
    raise TimeoutError(f"no answer in {DEADLINE:g} seconds")


def main(text: str) -> tuple[int, str]:
    """(exit status, stdout) for the hook payload `text`. Always status 0 and a decision object: a hook that exits non-zero blocks nothing, so a guard that fails refuses instead."""
    previous = signal.signal(signal.SIGALRM, late)
    try:
        signal.setitimer(signal.ITIMER_REAL, DEADLINE)
        reason = verdict(text)
    except Exception as exc:
        reason = f"The tracker guard is broken, so this command was not checked and is refused ({type(exc).__name__}: {exc}). Report it to the governor; the governor fixes the guard."
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    reason = reason.replace("\r\n", "\n").replace("\r", "\n")  # as the old guard's stdin read it
    body = '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":' + json.dumps(reason) + "}}"
    return 0, body if reason else ""


if __name__ == "__main__":
    status, answer = main(sys.stdin.buffer.read().decode("utf-8", "replace"))
    sys.stdout.write(answer)
    sys.exit(status)
