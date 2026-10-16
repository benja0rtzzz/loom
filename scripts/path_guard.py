#!/usr/bin/env python3
"""path_guard -- a seatbelt: a subagent deletes or moves only inside its own worktree or its own scratch folder.

tracker-guard.sh runs it for every subagent Bash call (the hook payload as JSON on stdin) and prints why a
command is refused, or nothing. It reads command text, and text cannot be read completely: it keeps out the common
accident, and the operating system's sandbox, which the maintainer turns on in their own settings, is the
enforcement. Refused because unreadable: a variable or a command's output as an operand, a pattern before `..`,
xargs on standard input, a script piped into a shell, `find -L` that erases, a brace list of more than 256 words,
quoting that does not close. A guard that fails ends non-zero and
tracker-guard.sh then refuses the call loudly. Not seen, so allowed (tests/test_tracker_guard.py names each): a
program that deletes by itself (python, perl, rsync --delete, cp -f, install, ln -f), a script file's own contents
(`bash script.sh`, `source`), a here-string given to a shell, a redirect's target, `tee`, `dd of=`, `sed -i`,
`git reset --hard`, `git checkout --`, `git worktree remove` and a copy or alias of a tool. Python 3.9+, stdlib.
"""
# What it reads, as a shell would see it (continuations joined, comments cut, quoting undone, braces expanded): rm, rmdir, unlink,
# shred, truncate, mv, `git clean` and find with -delete or -exec of anything (its operands are read as a command),
# behind a path, env assignments or a wrapper (env with -C and -S, timeout, nice, sudo, setsid, xargs, `uv run`, eval,
# a shell and its -c in any option cluster such as -lc), after any `cd` it can follow (a cd into a symlink lands where
# the symlink leads), through $(...) and backticks even inside double quotes, through <(...), and in the body of a
# heredoc given to a shell. A path is read as the kernel reads it: symlinks and `..` resolved, a final symlink left
# alone (rm and mv act on the link) except where the operation follows it (a mv destination, find -H, cd, git -C).
# The worktree is the cwd's linked git worktree under the main checkout's `.claude/worktrees/` (the routine's place for a
# unit's): a cwd in the main checkout or in a linked worktree kept elsewhere has none, and the worktree's `.git` is
# never the subagent's to delete: not by name, not by a dot pattern, and not by a find that erases (-delete, or -exec of rm, mv
# or a shell) from the worktree's top level, where it sits (`find . -delete`): such a find starts below the top. Scratch is the session's scratchpad (found from the payload's session
# id under the temp roots, or the directories in $LOOM_GUARD_SCRATCH) narrowed to the subagent's own folder in it: the
# folder named for its worktree, or the first folder below the scratchpad that its cwd is in.
from __future__ import annotations

import fnmatch
import functools
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile

WRAPPERS = {"command", "exec", "env", "nohup", "time", "timeout", "nice", "sudo", "doas", "xargs", "setsid", "ionice",
            "stdbuf", "caffeinate", "then", "do", "else", "elif", "if", "while", "until", "!", "{"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
REMOVERS = {"rm", "rmdir", "unlink", "shred", "truncate"}  # every operand that is not an option is erased or emptied
TAKES_VALUE = {"env": {"-u", "-C", "-S", "--chdir"}, "nice": {"-n"}, "sudo": {"-u", "-g", "-C", "-h", "-p"}, "doas": {"-u"},
               "timeout": {"-s", "-k"}, "xargs": {"-n", "-I", "-L", "-P", "-s", "-d", "-E", "-a", "-J", "-R", "-S"},
               "ionice": {"-c", "-n", "-p"}, "stdbuf": {"-i", "-o", "-e"}}
OPTION_VALUES = {"truncate": {"-s", "-r"}}  # an option of a remover that takes the next word
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GLOB = re.compile(r"[*?\[]")
SEPARATORS = set(";|&()")
REDIRECTS = set("<>&|;()")
SHELL_WORD = re.compile(r"(?<![\w./-])(?:\S*/)?(?:ba|z|da|k)?sh(?![\w.-])")  # a heredoc on such a line is a script


class Unreadable(Exception):
    """The command (or a part of it) cannot be read as words."""


def _git(cwd: str, *args: str) -> str:
    done = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


@functools.lru_cache(maxsize=32)
def worktree_of(cwd: str) -> str | None:
    """The unit worktree `cwd` is in (its real path), else None: a linked worktree that is a child of the main
    checkout's `.claude/worktrees/`. The main checkout is nobody's workspace, nor is a linked worktree kept elsewhere."""
    top, git_dir, common = (_git(cwd, "rev-parse", "--path-format=absolute", flag)
                            for flag in ("--show-toplevel", "--git-dir", "--git-common-dir"))
    if top and git_dir and common and os.path.realpath(git_dir) != os.path.realpath(common):
        top = os.path.realpath(top)
        units = os.path.join(os.path.dirname(os.path.realpath(common)), ".claude", "worktrees")
        return top if os.path.dirname(top) == units else None
    return None


def scratchpads(session: str | None = None) -> list:
    """The scratchpad directories: $LOOM_GUARD_SCRATCH (a path list) replaces discovery. Otherwise the session's
    own, `<temp root>/claude-<uid>/<project>/<session id>/scratchpad`, found from its id; none when the id is unknown."""
    chosen = os.environ.get("LOOM_GUARD_SCRATCH")
    if chosen:
        return sorted({os.path.realpath(p) for p in chosen.split(os.pathsep) if p})
    session = session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", session):
        return []
    roots = {tempfile.gettempdir(), "/tmp", "/private/tmp", os.environ.get("TMPDIR", "")} - {""}
    found = [p for root in roots for p in glob.glob(os.path.join(glob.escape(root), "claude-*", "*", session, "scratchpad"))]
    return sorted({os.path.realpath(p) for p in found})


def own_scratch(pads: list, cwd: str | None, worktree: str | None) -> list:
    """The folders of the scratchpads a subagent may delete in: the first folder below a scratchpad that its cwd is
    in, else the folder named for its worktree. Never a scratchpad itself, never a sibling's folder."""
    own = []
    for pad in pads:
        name = None
        if cwd and cwd.startswith(pad + os.sep):
            name = os.path.relpath(cwd, pad).split(os.sep)[0]
        elif worktree:
            name = os.path.basename(worktree)
        if name:
            own.append(os.path.join(pad, name))
    return own


def resolve(path: str, cwd: str, follow: bool = False) -> str:
    """The real path the kernel reaches, except that a final symlink stays a link (unless `follow`)."""
    path = os.path.expanduser(path)
    full = path if os.path.isabs(path) else os.path.join(cwd, path)
    if follow or path.endswith("/") or os.path.basename(full) in ("", ".", ".."):
        return os.path.realpath(full)
    return os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))


def braces(word: str, limit: int = 256) -> list:
    """A word as the shell expands its braces, before anything else: `{a,b}` is each alternative (nested lists, and the
    text around them, too), so `{/abs/a,/abs/b}` is two absolute paths and `{rm,-rf,/x}` a command. A `{x..y}` sequence
    stands for one word (digits or letters move no path); a word with white space was quoted, and `${` is no list."""
    if "{" not in word or re.search(r"\s", word):
        return [word]
    for found in re.finditer(r"(?<!\$)\{([^{}]*)\}", word):  # an innermost group; each word once, in order
        parts = found[1].split(",")
        if len(parts) > 1 or re.fullmatch(r"-?\w+\.\.-?\w+(?:\.\.-?\d+)?", found[1]):
            out = dict.fromkeys(w for p in (parts if len(parts) > 1 else ["0"]) for w in braces(word[:found.start()] + p + word[found.end():], limit))
            if len(out) > limit:
                raise Unreadable(f"{word[:40]!r} expands to more than {limit} words")
            return list(out)
    return [word]


def _balanced(text: str, start: int) -> tuple:
    """(the body, the index after it) of a `$(` whose body starts at `start`; unbalanced runs to the end."""
    depth, i, quote = 1, start, None
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            quote = None if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return text[start:], len(text)


def scan(command: str) -> tuple:
    """(text, scripts, inner): the command as the shell's lexer would hand it on, and what it hides. Line
    continuations are joined, comments are cut, heredoc bodies are cut (data), backticks outside quotes become
    separators. `scripts` are the heredoc bodies on a line that names a shell (a script), `inner` the command
    substitutions found inside double quotes (the tokenizer would see them as one word)."""
    out, scripts, inner, pending = [], [], [], []
    i, n, quote, word_start = 0, len(command), None, True
    while i < n:
        c = command[i]
        nxt = command[i + 1] if i + 1 < n else ""
        if quote == "'":
            out.append(c)
            quote = None if c == "'" else quote
            i += 1
            continue
        if c == "\\":
            if nxt == "\n":  # a continuation, in a word or a double-quoted string alike
                i += 2
                continue
            out.append(c + nxt)
            i, word_start = i + 2, False
            continue
        if quote == '"':
            if c == '"':
                quote = None
            elif c == "$" and nxt == "(":
                body, end = _balanced(command, i + 2)
                inner.append(body)
                out.append(command[i:end])
                i = end
                continue
            elif c == "`":
                end = command.find("`", i + 1)
                end = n if end < 0 else end
                inner.append(command[i + 1:end])
                out.append(command[i:end + 1])
                i = end + 1
                continue
            out.append(c)
            i += 1
            continue
        if c in "'\"":
            quote, word_start = c, False
            out.append(c)
        elif c == "#" and word_start:
            while i < n and command[i] != "\n":
                i += 1
            continue
        elif c == "`":
            out.append(" ; ")
            word_start = True
        elif c == "<" and nxt == "<" and command[i + 2:i + 3] != "<":  # a heredoc (`<<<` is a here-string)
            dash = command[i + 2:i + 3] == "-"
            found = re.match(r"\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1", command[i + 2 + dash:])
            if found:
                pending.append((found.group(2), dash))
                out.append(command[i:i + 2 + dash + found.end()])
                i += 2 + dash + found.end()
                word_start = False
                continue
            out.append(c)
        elif c == "\n":
            line = "".join(out).rsplit("\n", 1)[-1]
            out.append(c)
            i += 1
            for tag, dash in pending:
                body = []
                while i < n:
                    end = command.find("\n", i)
                    end = n if end < 0 else end
                    text = command[i:end]
                    i = min(end + 1, n)
                    if (text.lstrip("\t") if dash else text) == tag:
                        break
                    body.append(text)
                if SHELL_WORD.search(line):
                    scripts.append("\n".join(body))
            pending = []
            word_start = True
            continue
        else:
            out.append(c)
        if c not in "'\"":
            word_start = c in " \t\n;&|(){" or (c == "`")
        i += 1
    return "".join(out), scripts, inner


def simple_commands(text: str) -> list:
    """The scanned text as simple commands: (words, piped), `piped` when a pipe feeds the command. A
    redirection is dropped with its target; `<(` and `>(` open a command of their own."""
    lexer = shlex.shlex(text.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""  # scan() has cut the comments a shell would see; a # inside a word is only a character
    try:
        tokens = list(lexer)
    except ValueError as exc:
        raise Unreadable(f"its quoting cannot be read ({exc})")
    out, current, skip, was_piped = [], [], False, False
    for token in tokens:
        if skip:
            skip = False
        elif set(token) <= SEPARATORS or (token.endswith("(") and set(token) <= REDIRECTS):
            out.append((current, was_piped))
            current, was_piped = [], token == "|"
        elif set(token) <= REDIRECTS and ("<" in token or ">" in token):
            skip = True
        elif token != "$":  # the `$` of `$(`
            current.append(token)
    return [(words, p) for words, p in [*out, (current, was_piped)] if words]


class Reader:
    """Walks the simple commands of one Bash call, following `cd`, and collects what it cannot allow."""

    def __init__(self, cwd: str | None, locate, logical: str | None = None):
        self.cwd, self._locate, self._found, self.problems = cwd, locate, None, []
        self.logical = logical or cwd  # what the shell's $PWD says; `cd` resolves `..` against it, the kernel does not

    def place(self) -> tuple:
        """(roots, worktree, own scratch folders), looked up on first use: a call that deletes nothing costs no git."""
        if self._found is None:
            self._found = self._locate()
        return self._found

    @property
    def roots(self) -> list:
        return self.place()[0]

    @property
    def worktree(self) -> str | None:
        return self.place()[1]

    def within(self, path: str) -> bool:
        return any(path == root or path.startswith(root.rstrip("/") + "/") for root in self.roots)

    def reach(self, path: str, base: str | None, follow: bool = False) -> str | None:
        """Where `path` points from `base`, or None when it depends on something unseen."""
        if "$" in path or "`" in path:
            return None
        if base is None and not os.path.isabs(os.path.expanduser(path)):
            return None
        return resolve(path, base or "/", follow)

    def problem(self, text: str) -> None:
        if text not in self.problems:
            self.problems.append(text)

    def operand(self, path: str, what: str, whole: bool = False, follow: bool = False) -> None:
        """Check one path an operation reaches. A pattern is its directory's children; `whole` lets the
        worktree itself pass too (`find .`, a place git works in), never a temp root; `follow` is for an
        operation that goes through a final symlink."""
        glob_at, original = GLOB.search(path), path
        if glob_at:
            if ".." in path[glob_at.start():].replace("\\", "/").split("/"):
                self.problem(f"{what} {path!r} has a pattern before a `..`, which it cannot list")
                return
            head = path[:glob_at.start()]
            path = (head.rsplit("/", 1)[0] if "/" in head else ".") + "/__glob__"
        full = self.reach(path, self.cwd, follow)
        if full is None:
            self.problem(f"{what} {path!r} is made of a variable, a command's output or an unknown directory")
        elif not (full == self.worktree and whole) and not any(
                full != r and full.startswith(r.rstrip("/") + "/") for r in self.roots):
            self.problem(f"{what} {path.replace('/__glob__', '/*')!r} reaches {full.replace('/__glob__', '/*')}")
        elif self.worktree and self.ties(full, glob_at and original.rsplit("/", 1)[-1]):
            self.problem(f"{what} {original!r} reaches the worktree's .git, which ties it to the repository")

    def ties(self, full: str, pattern: str | None = None) -> bool:
        """Is `full` the worktree's `.git` (the file that ties it to the repository), or a pattern in the worktree's top
        directory that a shell lets match it: a name that starts with a dot, such as `.*` or `.g*`?"""
        tie = os.path.join(self.worktree, ".git")
        if pattern is not None:
            return os.path.dirname(full) == self.worktree and pattern[:1] in (".", "[") and fnmatch.fnmatch(".git", pattern)
        return full == tie or full.startswith(tie + os.sep)

    def chdir(self, target: str) -> None:
        """A shell's `cd`: `..` is taken against the logical path, then the kernel goes there for real."""
        target = os.path.expanduser(target)
        if target == "-" or "$" in target or "`" in target or (self.logical is None and not os.path.isabs(target)):
            self.cwd = self.logical = None
            return
        self.logical = os.path.normpath(os.path.join(self.logical or "/", target))
        self.cwd = os.path.realpath(self.logical)

    def command(self, words: list, piped: bool = False) -> None:
        words, via_xargs, moved = [w for word in words for w in braces(word)], False, None
        while words:
            head = words[0]
            base = os.path.basename(head.lstrip("\\"))
            if ASSIGN.match(head):
                words.pop(0)
            elif base == "uv" and words[1:2] == ["run"]:
                words = words[2:]
                while words and words[0].startswith("-"):
                    words.pop(0)
            elif base in WRAPPERS:
                words.pop(0)
                via_xargs = via_xargs or base == "xargs"
                while words and (words[0].startswith("-") or re.fullmatch(r"[0-9][0-9.]*[smhd]?", words[0])
                                 or (base == "env" and ASSIGN.match(words[0]))):
                    option = words.pop(0)
                    value = words.pop(0) if option in TAKES_VALUE.get(base, ()) and words else None
                    if base == "env" and option == "-S" and value is not None:
                        return self.parts(" ".join([value, *words]))  # env splits the string into a command line
                    if base == "env" and option in ("-C", "--chdir"):
                        moved = value
                    elif base == "env" and option.startswith("--chdir="):
                        moved = option.partition("=")[2]
            elif base == "eval":
                return self.parts(" ".join(words[1:]))
            elif base in SHELLS:
                return self.shell(words[1:], piped)
            else:
                break
        if not words:
            return
        if moved is not None:
            saved = self.cwd, self.logical
            self.chdir(moved)
            try:
                return self.run(words, via_xargs)
            finally:
                self.cwd, self.logical = saved
        self.run(words, via_xargs)

    def run(self, words: list, via_xargs: bool) -> None:
        name, args = os.path.basename(words[0].lstrip("\\")), words[1:]
        if name in ("cd", "pushd"):
            self.chdir(next((a for a in args if not a.startswith("-")), os.environ.get("HOME", "/")))
        elif name in REMOVERS or name == "mv":
            if via_xargs:
                self.problem(f"{name} through xargs takes its operands from standard input, which cannot be seen")
            self.operands(name, args)
        elif name == "git":
            self.git(args)
        elif name == "find":
            self.find(args)

    def shell(self, args: list, piped: bool) -> None:
        """A shell: its `-c` string is a script (the option may sit in a cluster, `-lc`); with no string and no
        script file it reads standard input, which is only readable when a heredoc gave it (scan() read that)."""
        string, takes, operands = None, False, []
        for index, arg in enumerate(args):
            if takes:
                takes = False
            elif arg == "--":
                operands = args[index + 1:]
                break
            elif re.fullmatch(r"[-+][A-Za-z]*[oO]", arg):
                takes = True
            elif re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg):
                string = "" if string is None else string
            elif not arg.startswith(("-", "+")):
                operands = args[index:]
                break
        if string is not None:
            if operands:
                self.parts(operands[0])
        elif not operands and piped:
            self.problem("a script piped into a shell cannot be read")

    def parts(self, text: str) -> None:
        text, scripts, inner = scan(text)
        for body in [*scripts, *inner]:
            self.parts(body)
        for words, piped in simple_commands(text):
            self.command(words, piped)

    def operands(self, name: str, args: list) -> None:
        after, sources, dests, takes = False, [], [], OPTION_VALUES.get(name, set())
        for index, arg in enumerate(args):
            if after:
                sources.append(arg)
            elif arg == "--":
                after = True
            elif arg in ("-t", "--target-directory") and name == "mv" and index + 1 < len(args):
                dests.append(args[index + 1])
            elif arg.startswith("--target-directory="):
                dests.append(arg.split("=", 1)[1])
            elif not arg.startswith("-") and not (index and args[index - 1] in {"-t", "--target-directory", *takes}):
                sources.append(arg)
        if name == "mv" and not dests and len(sources) > 1:
            dests.append(sources.pop())  # the last operand is where it goes
        for target in sources:
            self.operand(target, name)
        for target in dests:
            self.operand(target, name, follow=True)  # a destination that is a symlink to a directory is moved into

    def git(self, args: list) -> None:
        """`git clean` works in the repository around the directory it runs in (-C moves it)."""
        cwd, index = self.cwd, 0
        while index < len(args) and args[index].startswith("-"):
            arg = args[index]
            if arg == "-C" and index + 1 < len(args):
                cwd = self.reach(args[index + 1], cwd, follow=True)
                index += 1
            elif arg in ("-c", "--exec-path", "--namespace") and index + 1 < len(args):
                index += 1
            elif arg.startswith(("--git-dir=", "--work-tree=")):
                self.operand(arg.split("=", 1)[1], "git " + arg.split("=", 1)[0], whole=True)
            index += 1
        if args[index:index + 1] != ["clean"]:
            return
        if cwd is None or not self.within(cwd):
            self.problem(f"git clean in {cwd or 'an unknown directory'}")
            return
        rest = args[index + 1:]
        saved, self.cwd = self.cwd, cwd
        for i, spec in enumerate(rest):
            if not spec.startswith("-") and (i == 0 or rest[i - 1] not in ("-e", "--exclude")):
                self.operand(spec, "git clean")
        self.cwd = saved

    def find(self, args: list) -> None:
        follow, erasing_symlinks = False, False
        while args and args[0] in ("-H", "-L", "-P", "-E", "-X", "-x", "-s"):
            follow = follow or args[0] in ("-H", "-L")
            erasing_symlinks = erasing_symlinks or args[0] == "-L"
            args = args[1:]
        starts = []
        for arg in args:
            if arg.startswith(("-", "(", "!")) or arg in (")", ","):
                break
            starts.append(arg)
        execs, delete = [], "-delete" in args
        for index, arg in enumerate(args):
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                run = args[index + 1:]
                for stop, word in enumerate(run):
                    if word in (";", "+"):
                        run = run[:stop]
                        break
                if run:
                    execs.append(run)
        erases = delete or any(os.path.basename(word.lstrip("\\")) in REMOVERS | SHELLS | {"mv", "eval"}
                               for run in execs for word in run)
        for run in execs:
            self.command(run)  # what find runs is judged as the command it is: `{}` is a path under the start
        if erases:
            if erasing_symlinks:
                self.problem("find -L erases through symlinks it cannot list")
            for start in starts or ["."]:
                self.operand(start, "find", whole=True, follow=follow)
                if self.worktree and self.reach(start, self.cwd, follow) == self.worktree:  # its top level holds `.git`, and -delete takes it
                    self.problem(f"find {start!r} erases from the worktree's top level, so it reaches the worktree's .git: start below it")


def refusals(command: str, cwd: str, session: str | None = None) -> list:
    here = os.path.isdir(cwd)
    real = os.path.realpath(cwd) if here else None

    def locate() -> tuple:
        worktree = worktree_of(cwd) if here else None
        own = own_scratch(scratchpads(session), real, worktree)
        return [r for r in [worktree, *own] if r], worktree, own

    reader = Reader(real, locate, os.path.normpath(cwd) if here else None)
    try:
        reader.parts(command)
    except Unreadable as exc:
        reader.problem(str(exc))
    if not reader.problems:
        return []
    _, worktree, own = reader.place()
    where = f"its worktree {worktree}" if worktree else "no worktree: the main checkout is no subagent's"
    folder = ", ".join(own) if own else "none: no scratchpad folder is known for it"
    return [f"A subagent deletes or moves only inside its own worktree or its own scratch folder ({where}; scratch: "
            f"{folder}). Refused: " + "; ".join(reader.problems[:3])
            + ". Report what has to go; the governor removes it."]


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        command = (payload.get("tool_input") or {}).get("command")
        found = refusals(str(command or ""), str(payload.get("cwd") or os.getcwd()), payload.get("session_id"))
    except Exception as exc:  # a guard that fails ends non-zero, and the caller refuses the call: never let one through unread
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(found))
    return 0


if __name__ == "__main__":
    sys.exit(main())
