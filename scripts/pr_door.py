"""The parts both PR doors share: a refusal, the one place a door starts a process, and how a PR body is read.

scripts/pr-open.sh and scripts/pr-land.sh are wrappers that run scripts/pr_open.py and scripts/pr_land.py, where
every decision of a door is a function that tests/test_pr_open.py and tests/test_pr_land.py call in-process. A door
starts a process (gh, git, uv, another script) only through `Shell.run`, so a test hands it a Shell whose `run`
answers from memory; the process tests (tests/test_pr_doors.py) keep what only a process shows. Stdlib only, Python
3.11+ (the wrappers ask uv for it).
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import danger

HERE = Path(__file__).resolve().parent
# GitHub's real edits of a PR body: the landing spends one; tracker.py MAX_EDITS is the same number.
MAX_BODY_EDITS = 3
GH_SECONDS = 120  # a gh (and no other child) that never answers must not hang a door
NEUTRAL = "the goal branch"  # a subject that is no `type:`: danger.py checks a header against one commit's diff, never a goal's
# The generated body's two slots, which pr-land.sh fills: the whole of `## Decision`, and the one line under `## Verified`.
LANDING_SLOT = "Landing: pending (pr-land.sh writes it)"
VERIFIED_SLOT = "pending (pr-land.sh runs the suite on main plus the goal branch)"
_WORD = re.compile(r"[^ \t\n\r\f\v]+")
# What GitHub closes an issue on: a keyword, then `#N`, `owner/repo#N`, `GH-N` or the issue's URL, a line break or a colon between.
_CLOSING = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s*"
                      r"(?:#[0-9]+|[\w.-]+/[\w.-]+#[0-9]+|GH-[0-9]+|https?://[^\s/]+/[^\s/]+/[^\s/]+/issues/[0-9]+)")


class Refusal(Exception):
    """A door refuses: `<door>: <message>` on stderr and exit `code`, with nothing written."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.message, self.code = message, code


class Usage(Exception):
    """Arguments the door does not read: its usage on stderr and exit 2."""


class Failed(Exception):
    """A process the door ran failed: its own output has been relayed, and the door exits with its code."""

    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


@dataclass
class Proc:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def text_of(raw: bytes) -> str:
    """Bytes as text with nothing lost: a byte that is not UTF-8 stays a lone surrogate and names the same file back."""
    return raw.decode("utf-8", "surrogateescape")


def emit(stream, text: str) -> None:
    """Write to a stream that may not take a lone surrogate (stdout is strict): it is shown replaced, never a crash."""
    try:
        stream.write(text)
    except UnicodeEncodeError:
        stream.write(text.encode("utf-8", "replace").decode("utf-8"))
    stream.flush()


def relay(done: Proc) -> None:
    """What a process printed, passed on as the door's own output."""
    emit(sys.stdout, done.stdout)
    emit(sys.stderr, done.stderr)


@dataclass
class Signals:
    harm: str = ""
    authority: str = ""
    holds: list[tuple[str, str]] = field(default_factory=list)  # (letter, sentence): a decision question for the maintainer
    flags: list[str] = field(default_factory=list)  # a trigger for one blind review
    refused: str = ""  # the sentence that refuses a header the diff contradicts


def read_signals(text: str) -> Signals:
    found = Signals()
    for line in text.split("\n"):
        kind, first, second = (line.split("\t", 2) + ["", ""])[:3]
        if kind in ("harm", "authority"):
            setattr(found, kind, first)
        elif kind == "hold":
            found.holds.append((first, second))
        elif kind == "flag":
            found.flags.append(first)
        elif kind == "refuse":
            found.refused = first
    if not (found.harm.startswith("Harm estimate:") and found.authority.startswith("Authority:")):
        raise Refusal(f"scripts/danger.py printed no signals I can read: '{text.rstrip(chr(10))}'")
    return found


class Shell:
    """Every process a door starts. `run` is the one place; a test hands the door a Shell whose `run` answers from
    memory (tests/doors.py), so a decision is tested without a process."""

    def __init__(self, env: dict | None = None, cwd: Path | str | None = None):
        self.env = dict(os.environ if env is None else env)
        self.cwd = Path(cwd) if cwd else None

    @property
    def gh_bin(self) -> str:
        return self.env.get("GH") or "gh"

    @property
    def uv_bin(self) -> str:
        """The suite's runner: `UV` as the caller set it, which pr-land.sh passes as DOOR_UV because `uv run` overwrites UV."""
        return self.env.get("DOOR_UV") or self.env.get("UV") or "uv"

    def run(self, argv: list, *, cwd: Path | str | None = None, env: dict | None = None, merge: bool = False) -> Proc:
        """`merge` folds stderr into stdout (a suite's log is one stream)."""
        child = dict(self.env if env is None else env)
        child["GH"] = self.gh_bin  # tracker.sh, which counts a body's edits, reads the same variable
        try:
            done = subprocess.run([str(a) for a in argv], cwd=cwd or self.cwd, env=child, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT if merge else subprocess.PIPE, timeout=GH_SECONDS if str(argv[0]) == self.gh_bin else None)
        except subprocess.TimeoutExpired:
            return Proc(124, "", f"{argv[0]}: no answer in {GH_SECONDS} s, stopped (it may have done its work: look before rerunning)\n")
        except FileNotFoundError:
            return Proc(127, "", f"{argv[0]}: command not found\n")
        except PermissionError:
            return Proc(126, "", f"{argv[0]}: permission denied\n")
        return Proc(done.returncode, text_of(done.stdout), text_of(done.stderr or b""))

    def gh(self, *args: str) -> Proc:
        return self.run([self.gh_bin, *args])

    @functools.cached_property
    def main_checkout(self) -> Path:
        """The checkout the doors run from, found from any worktree of it."""
        done = self.run(["git", "rev-parse", "--git-common-dir"])
        if done.returncode:
            raise Refusal("not inside a git checkout.")
        return (Path(self.cwd or ".") / done.stdout.strip() / "..").resolve()

    def git(self, *args: str, cwd: Path | str | None = None) -> Proc:
        """Hooks come from the main checkout only: the relative `core.hooksPath` would run a `.githooks` a worker planted in a worktree."""
        return self.run(["git", "-c", f"core.hooksPath={self.main_checkout}/.githooks", *args], cwd=cwd)

    beyond = staticmethod(danger.manifests_beyond)  # the pyproject.toml files a change moves past their dependencies, read in this process

    def which(self, name: str) -> str | None:
        return shutil.which(name, path=self.env.get("PATH"))

    def danger(self, *args: str, cwd: Path | str | None = None) -> Proc:
        """scripts/danger.py `outcome`: DANGER_BIN when the environment names one (a test's stub), else the script through uv."""
        stub = self.env.get("DANGER_BIN")
        door = [stub] if stub else ["uv", "run", "--offline", "--no-project", "--python", ">=3.11", "python", HERE / "danger.py"]
        return self.run([*door, "outcome", *args], cwd=cwd)


class Scratch:
    """A temp directory under TMPDIR and, once asked, a throwaway worktree in it: `close` removes both on every exit path."""

    def __init__(self, shell: Shell, prefix: str):
        self.shell = shell
        self.dir = Path(tempfile.mkdtemp(prefix=prefix, dir=shell.env.get("TMPDIR") or "/tmp"))
        self.wt = self.dir / "head"

    def add(self, ref: str) -> None:
        if self.shell.git("worktree", "add", "-q", "--detach", str(self.wt), ref).returncode:
            raise Refusal(f"could not check out {ref} in a throwaway worktree.")

    def close(self) -> None:
        self.shell.git("worktree", "remove", "--force", str(self.wt))
        shutil.rmtree(self.dir, ignore_errors=True)
        self.shell.git("worktree", "prune")


def guarded(door: str, usage: str, work) -> int:
    """Run a door's `work`: a refusal is `<door>: <message>` on stderr and its exit code, bad arguments its usage and 2, a failed process its code."""
    try:
        return work() or 0
    except Usage:
        emit(sys.stderr, usage)
        return 2
    except Refusal as refusal:
        emit(sys.stderr, f"{door}: {refusal.message}\n")
        return refusal.code
    except Failed as failed:
        return failed.code


def hold_line(letter: str, sentence: str) -> str:
    return f"Hold {letter}: it {sentence}."


def need(done: Proc) -> str:
    """The stdout of a process the door cannot go on without (`set -e`): a failure relays its output and ends the door
    with its code. Trailing newlines go, as a shell's command substitution drops them."""
    if done.returncode:
        relay(done)
        raise Failed(done.returncode)
    return done.stdout.rstrip("\n")


def ran(done: Proc) -> Proc:
    """A git or gh call that must succeed (`set -e`): its output is the door's, and its failure ends the door."""
    relay(done)
    if done.returncode:
        raise Failed(done.returncode)
    return done


def edits_spent(shell: Shell, number: str | int) -> int:
    done = shell.run([HERE / "tracker.sh", "edits", str(number), "--count"])  # tracker.sh's count of the PR body's real edits
    if done.returncode == 0:
        try:
            return int(done.stdout.strip())
        except ValueError:
            pass
    raise Refusal(f"could not count PR #{number}'s body edits.")


def lf(text: str) -> str:
    """CRLF as LF: GitHub's web editor and a Windows editor write the first, and a carriage return is no part of a line."""
    return text.replace("\r\n", "\n")


def word_count(*texts: str) -> int:
    """Words of the texts: a word is a run of ASCII non-whitespace, as .githooks/commit-msg and `wc -w` in the C locale count."""
    return sum(len(_WORD.findall(text)) for text in texts)


def closing(text: str) -> str | None:
    """The first closing keyword that names an issue: GitHub closes that issue when the text reaches main (a goal closes at demo acceptance)."""
    found = _CLOSING.search(text)
    return " ".join(found[0].split()) if found else None
