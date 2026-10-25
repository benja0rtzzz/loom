"""tracker_guard -- the PreToolUse hook that keeps the doors the only way to the tracker (scripts/tracker-guard.sh starts it).
It reads the hook payload on stdin and denies a Bash command that writes the tracker without passing the issue contract: the bare tool is denied, the wrapper is not.
The wrapper's own `gh issue create` is invisible here: this inspects the Bash command string, and that call happens inside the script.
Raw `git commit` is denied to every agent, as `git push` is (the doors commit and push inside their own process). Raw `gh pr create|merge` are denied the same way; their doors are scripts/pr-open.sh and scripts/pr-land.sh. There are no comments (docs/protocols/module-routine.md, Issues and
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
are scripts/path_guard.py's, the one reader of delete verbs, run in process. A guard that is itself broken refuses the call and says so, never lets it through unread. It refuses what reaches GitHub or main, so text that runs nothing is no call (`bare_text`).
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
GIT_COMMIT = CALL + DIR + lit("git") + GIT_OPTIONS + SP + "+" + lit("commit") + END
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
    ((GIT_COMMIT,),
     "Agents never commit raw: git commit is refused for every agent. scripts/pr-open.sh commits a unit; stage your change, write its commit message to a file and report."),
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


# Text that runs nothing is no call: a reader's arguments, and the program a python is given unless it can start a process (then it is a shell's text); what is not read as a shell reads it leaves the command whole.
READERS = frozenset({"grep", "egrep", "fgrep", "rg", "head", "tail", "wc", "ls", "uniq", "cut", "tr", "diff"})
RUNS = re.compile(r"system|[Pp]open|exec|spawn|subprocess|shell|eval|__import__|importlib|runpy|ctypes|getattr")  # python that can run a command
EXEC = re.compile(r"""["']?-(?:-(?:pre|hostname-bin|open-files-in-pager)|\w*O)""")  # the options of rg and git grep that run a command
UV = frozenset({"--offline", "--no-project", "--frozen", "--locked", "--no-sync", "--isolated", "-q", "--quiet"})  # the flags of `uv run` that take no value
WORD = r"""(?:\\.|'[^']*'|"(?:\\.|[^"\\`$]|\$(?!\())*"|[^\s;&|()<>\\'"`$]|\$(?![('"]))+"""
TOKEN = re.compile(rf"(?P<ws>[ \t]+|\\\n)|(?P<nl>\n)|(?P<redir>&>>?|<<<|<<-?|<>|>>|>\||>&|<&|[<>])|(?P<op>&&|\|\||;;|;&|\|&|[;&|()])|(?P<comment>#[^\n]*)|(?P<word>{WORD})", re.S)


_Unsure = ValueError  # the text is not read as a shell reads it: nothing in it is blanked


def _bodies(text: str, pos: int, pending: list) -> int:
    """Take the heredoc bodies that start at `pos`, the line after their introducers, onto the commands they feed; returns where the text goes on."""
    for command, tag, dash, quoted in pending:
        found = re.compile(("^\t*" if dash else "^") + re.escape(tag) + "$", re.M).search(text, pos)
        end = found.start() if found else len(text)
        if not quoted and ("`" in text[pos:end] or "$(" in text[pos:end]):  # an unquoted heredoc expands its substitutions
            raise _Unsure
        command["bodies"].append((pos, end))
        pos = min(found.end() + 1, len(text)) if found else len(text)
    return pos


def _commands(text: str) -> list:
    """The simple commands of `text` as a shell splits them, operators, redirections and comments left out: {"piped", "words": (raw, start, end), "bodies": the heredoc spans it is fed}."""
    out, pending, pos, cur = [], [], 0, {"piped": False, "words": [], "bodies": []}
    while pos < len(text):
        found = TOKEN.match(text, pos)
        if found is None:  # a substitution, `$'`, quoting that does not close
            raise _Unsure
        kind, raw, start, pos = found.lastgroup, found[0], found.start(), found.end()
        if kind == "word":
            cur["words"].append((raw, start, pos))
        elif kind == "redir":
            if text.startswith("(", pos):  # process substitution
                raise _Unsure
            target = re.compile(rf"[ \t]*({WORD})", re.S).match(text, pos)
            if target and raw in ("<<", "<<-"):
                tag = re.sub(r"[\\'\"]", "", target[1])
                pending.append((cur, tag, raw == "<<-", tag != target[1]))
            pos = target.end() if target else pos
        elif kind == "op" or kind == "nl" and cur["words"]:
            if raw == "(" and cur["piped"]:  # a pipe into a subshell is a pipe into a shell
                raise _Unsure
            out += [cur] * bool(cur["words"])
            cur = {"piped": raw in ("|", "|&"), "words": [], "bodies": []}
        if kind == "nl":  # an empty line after `|` or `&&` goes on with the pipe
            pos, pending = _bodies(text, pos, pending), []
    return out + [cur] * bool(cur["words"])


def _kind(raws: list) -> tuple:
    """("reader" or "python" or None, the index of the first argument) of a command's words, behind env assignments, uv's flags and the wrappers `uv run`, `env`, `command` and `timeout N`.
    `git grep` and `git log` read; a reader that can run a command (EXEC) is none."""
    k = 0
    while k < len(raws):
        nxt = raws[k + 1] if k + 1 < len(raws) else ""
        if re.match(r"[A-Za-z_]\w*=", raws[k]) or raws[k] in UV or raws[k].rsplit("/", 1)[-1] in ("env", "command"):
            k += 1
        elif raws[k:k + 2] == ["uv", "run"] or raws[k] == "timeout" and re.fullmatch(r"\d+(\.\d+)?[smhd]?", nxt):
            k += 2
        else:
            break
    name = raws[k].rsplit("/", 1)[-1] if k < len(raws) and re.fullmatch(r"[\w./+-]+", raws[k]) else ""
    if name == "git":
        while raws[k + 1:k + 2] in (["--no-pager"], ["-C"]):
            k += 2 if raws[k + 1] == "-C" else 1
        name, k = ("grep", k + 1) if raws[k + 1:k + 2] in (["grep"], ["log"]) else ("", k)
    if name in READERS and not any(EXEC.match(arg) for arg in raws[k + 1:]):
        return "reader", k + 1
    return ("python" if re.fullmatch(r"python[0-9.]*", name) else None), k + 1


def _code(words: list, k: int) -> tuple:
    """(the span of the `-c` program among python's arguments from `k`, whether there is one): a module, a script or stdin has none."""
    while k < len(words) and re.fullmatch(r"-[A-Za-z]+", words[k][0]) and not words[k][0].endswith("m"):
        if words[k][0].endswith("c"):
            return (words[k + 1][1:], True) if k + 1 < len(words) else (None, False)
        k += 2 if words[k][0] in ("-W", "-X") else 1
    return None, False


def bare_text(command: str) -> str:
    """`command` with the text that runs nothing blanked: a reader's arguments, and a python's program (its `-c` code, the heredoc bodies it is fed). The rules read the rest as they always did."""
    try:
        commands = _commands(command)
    except _Unsure:
        return command
    spans = []
    for simple in commands:
        kind, k = _kind([word[0] for word in simple["words"]])
        code, given = _code(simple["words"], k) if kind == "python" else (None, False)
        programs = simple["bodies"] + ([code] if code else [])
        if kind == "python" and any(RUNS.search(command[a:b]) for a, b in programs):  # a program that can run a command is a shell's text
            kind, given = None, False
        if simple["piped"] and kind != "reader" and not given:  # a pipe into a shell, `xargs` or a python that reads its program from the pipe or can run it
            return command
        if kind:
            spans += programs + ([word[1:] for word in simple["words"][k:]] if kind == "reader" else [])
    for start, stop in sorted(spans, reverse=True):
        command = command[:start] + "x" + "\n" * command[start:stop].endswith("\n") + command[stop:]
    return command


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
    lines = set(bare_text(command).split("\n"))  # a rule holds if any line matches: a repeated line is read once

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
