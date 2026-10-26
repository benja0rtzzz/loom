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
from loom.util.procgroup import end_group

__all__ = ["LAND_DOOR", "OPEN_DOOR", "PLUGIN", "WORKTREES", "Done", "DevloopError", "checkout", "clean_env", "git", "goal_branch", "run",
           "sealed_env", "tests_env"]

WORKTREES = Path(".claude") / "worktrees"
PLUGIN = Path("clients") / "claude-code"  # Loom's Claude Code plugin, in the checkout
OPEN_DOOR, LAND_DOOR = "unit.sh", "land.sh"  # the two doors, in the checkout's scripts/: the loop's only way to commit a unit and land a goal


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


#: What a worker's tests never see of Loom or of the maintainer's logins: Loom's address (the variables the plugin reads), and the
#: tokens `gh` and git hosts take from the environment. The suite's own lock variables stay.
_LOOM_KEEP = ("LOOM_SUITE_LOCK", "LOOM_SUITE_LOCK_HELD", "LOOM_SUITE_REPORT")
_TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def tests_env(tmp: Path) -> dict[str, str]:
    """The environment a unit's covering tests run in: this process's without the virtualenv, any `LOOM_*` variable but the suite's
    own (Loom's Agent API, the events adapter) and the host tokens, with `TMPDIR` the folder made for
    this run alone (the one place besides the worktree the sandbox lets it write)."""
    env = {k: v for k, v in clean_env().items() if not (k.startswith("LOOM_") and k not in _LOOM_KEEP) and k not in _TOKENS}
    return {**env, "TMPDIR": str(tmp)}


#: What a sealed run is given of this process's environment: what a pytest run under uv needs, and nothing else (the suite's own lock
#: variables stay).
_SEALED_KEEP = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TZ", "LANG", "UV_CACHE_DIR", "HYPOTHESIS_PROFILE", *_LOOM_KEEP,
)


def sealed_env(tmp: Path) -> dict[str, str]:
    """The environment of a run whose tests are a model's own writing (a native worker's): the names of `_SEALED_KEEP` and the locale
    (`LC_*`) from this process's, with `TMPDIR` as in `tests_env`. An allowlist where `tests_env` is a denylist, since a denylist hands
    on whatever it forgot (a provider's `*_API_KEY`, a login's token), and a failing run's output goes back to the model."""
    env = {k: v for k, v in os.environ.items() if k in _SEALED_KEEP or k.startswith("LC_")}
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
            start_new_session=True,  # its own process group: `end_group` ends it and what it started
        )
    except FileNotFoundError:
        return Done(127, "", f"{argv[0]}: command not found")
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), timeout=timeout)
    except TimeoutError:
        await end_group(proc)
        raise DevloopError(f"{' '.join(argv[:3])} ... ran over {timeout:.0f}s and was killed") from None
    except asyncio.CancelledError:  # the child running this handler was stopped: nothing it started outlives it
        await end_group(proc)
        raise
    return Done(proc.returncode if proc.returncode is not None else -1, out.decode(errors="replace"), err.decode(errors="replace"))


async def git(*args: str, cwd: Path) -> str:
    """The stdout of one git command, or `DevloopError` with what git said."""
    done = await run(["git", *args], cwd=cwd, timeout=300.0)
    if done.code:
        raise DevloopError(f"git {args[0]} failed in {cwd}: {(done.err or done.out).strip()[-300:]}")
    return done.out


async def goal_branch(root: Path, goal: int) -> str | None:
    """The local goal branch of goal N (`goal/<N>-<slug>`, the door's), or None while the goal has none (its first unit makes it).
    More than one refuses: the maintainer removes the others."""
    found = (await git("for-each-ref", "--format=%(refname:short)", f"refs/heads/goal/{goal}-*", cwd=root)).split()
    if len(found) > 1:
        raise DevloopError(f"the checkout holds several goal branches for goal #{goal} ({', '.join(found)}): the maintainer removes the others")
    return found[0] if found else None
