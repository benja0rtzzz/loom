"""Where the dev loop starts a process, and which checkout it works in.

Every handler of this package starts what it starts through `run`, so each has a bound and a test can
stand in for the process (`monkeypatch.setattr(proc, "run", ...)`) and see exactly the argv that would run.
The checkout is the directory Loom was started in (DESIGN.md names no path in a bundle): the one that holds
`.claude/worktrees/`, the doors and the plugin. Nothing here writes; the handlers decide what they run.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from loom.errors import LoomError
from loom.tools.children import PARENT_ADAPTER_ENV, PARENT_API_ENV

__all__ = ["LAND_DOOR", "OPEN_DOOR", "PLUGIN", "WORKTREES", "Done", "DevloopError", "checkout", "clean_env", "git", "run", "session_env", "tests_env"]

WORKTREES = Path(".claude") / "worktrees"
PLUGIN = Path("clients") / "claude-code"  # Loom's Claude Code plugin, in the checkout
OPEN_DOOR, LAND_DOOR = "pr-open.sh", "pr-land.sh"  # the two doors, in the checkout's scripts/: the loop's only way to GitHub


class DevloopError(LoomError):
    """A handler of the loop cannot do what it was asked; `str()` says why. The executor records it as a failed action."""


@dataclass(frozen=True)
class Done:
    code: int
    out: str
    err: str


def checkout() -> Path:
    """The checkout Loom was started in: the top level of a git repository whose `.git` is a folder (a linked worktree's is a
    file, and a loop started from one would make worktrees under it)."""
    root = Path.cwd()
    if not (root / ".git").is_dir():
        raise DevloopError(f"the dev loop works in the checkout it was started in, and {root} is not one (no .git folder)")
    return root


def clean_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """This process's environment without the virtualenv it runs in (a command started in a worktree uses the worktree's own),
    then `extra`."""
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    return {**env, **(extra or {})}


def session_env() -> dict[str, str]:
    """The environment of a harness session: this process's, without the link to its parent (the address a child reports to is the
    handler's, not the session's: the hooks get the events address the harness is told, and nothing else of Loom's)."""
    return {k: v for k, v in os.environ.items() if k not in (PARENT_API_ENV, PARENT_ADAPTER_ENV)}


#: What a worker's tests never see of Loom or of the maintainer's logins: Loom's address and its parent link (the variables the plugin
#: and `loom.tools.children` read), and the tokens `gh` and git hosts take from the environment. The suite's own lock variables stay.
_LOOM_KEEP = ("LOOM_SUITE_LOCK", "LOOM_SUITE_LOCK_HELD", "LOOM_SUITE_REPORT")
_TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def tests_env(tmp: Path) -> dict[str, str]:
    """The environment a unit's covering tests run in: this process's without the virtualenv, any `LOOM_*` variable but the suite's
    own (the parent's Agent API, the events adapter, a child's parent link) and the host tokens, with `TMPDIR` the folder made for
    this run alone (the one place besides the worktree the sandbox lets it write)."""
    env = {k: v for k, v in clean_env().items() if not (k.startswith("LOOM_") and k not in _LOOM_KEEP) and k not in _TOKENS}
    return {**env, "TMPDIR": str(tmp)}


async def run(
    argv: Sequence[str | Path], *, cwd: Path, env: Mapping[str, str] | None = None, stdin: str | None = None, timeout: float = 1800.0,
) -> Done:
    """`argv` run in `cwd`, to its end or to `timeout` seconds (then it is killed and `DevloopError` says so). A program that is
    not there is exit 127, as a shell says it."""
    argv = [str(a) for a in argv]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=dict(env) if env is not None else None,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return Done(127, "", f"{argv[0]}: command not found")
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise DevloopError(f"{' '.join(argv[:3])} ... ran over {timeout:.0f}s and was killed") from None
    return Done(proc.returncode if proc.returncode is not None else -1, out.decode(errors="replace"), err.decode(errors="replace"))


async def git(*args: str, cwd: Path) -> str:
    """The stdout of one git command, or `DevloopError` with what git said."""
    done = await run(["git", *args], cwd=cwd, timeout=300.0)
    if done.code:
        raise DevloopError(f"git {args[0]} failed in {cwd}: {(done.err or done.out).strip()[-300:]}")
    return done.out
