"""``staged_change`` — the change a harness left in its workspace, read from git.

Loom takes a harness's change from the workspace's own git after the run, never
from the harness's words: it stages everything the run left (a harness never
stages, commits or pushes), then reads the staged patch against HEAD. The one
caller shape is a git worktree whose top level is the workspace itself, so the
patch holds the whole workspace and nothing beside it.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from ..errors import LoomError

#: Repository-selecting variables a calling git hook exports; left in place they
#: would point these commands at the hook's repository instead of the workspace's.
_REPO_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)

#: Options that make the patch a function of the tree alone, not of the host's git config.
_PATCH_OPTIONS = (
    "--cached", "--binary", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
    "--src-prefix=a/", "--dst-prefix=b/",
)


class GitError(LoomError):
    """git failed where it should have answered."""


class NotAWorktree(GitError):
    """The workspace is not an existing directory that is the top level of a git worktree."""


async def _git(workspace: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in _REPO_VARS}
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=workspace, env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise GitError("git not found on PATH") from exc
    out, err = await proc.communicate()
    if proc.returncode != 0:
        tail = err.decode(errors="replace").strip().splitlines()[-4:]
        raise GitError(f"git {args[0]} exited {proc.returncode}: {' | '.join(tail) or '<no stderr>'}")
    return out.decode(errors="replace")


async def require_worktree(workspace: Path) -> None:
    """Refuse a workspace that is not an existing directory, or not the top level of a git worktree."""
    if not workspace.is_dir():
        raise NotAWorktree(f"workspace {str(workspace)!r} is not an existing directory")
    try:
        top = (await _git(workspace, "rev-parse", "--show-toplevel")).strip()
    except GitError as exc:
        raise NotAWorktree(f"workspace {str(workspace)!r} is not a git worktree: {exc}") from exc
    if Path(top).resolve() != workspace.resolve():
        raise NotAWorktree(f"workspace {str(workspace)!r} is inside the worktree at {top!r}, not its top level")


async def staged_change(workspace: Path) -> str:
    """Stage everything in the workspace and return the staged patch against HEAD ("" for no change)."""
    await require_worktree(workspace)
    await _git(workspace, "add", "--all")
    return await _git(workspace, "diff", *_PATCH_OPTIONS)
