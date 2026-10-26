"""A native worker's capabilities: its file tools and its covering tests (`loom.harness.native` drives them).

``files`` is the reference MCP file server's own tools (read, write, edit, search, list, create a folder) through the bridge
(`loom.tools.mcp`), bound as ``loom_devloop.native:files.read_text_file`` with ``workspace: true``; nothing a server offers is rebuilt.
The worktree is held twice: the server is started with only it as its allowed folder, and `Confined` refuses a path argument before the
server is called when it resolves outside the worktree (absolute, ``..``, a symlink out, a ``~``) or into git's folder, whose config can
run a program when Loom stages the change. The refusal is a handler error the model reads.

``run_tests`` runs the tests that cover what the worktree differs from HEAD by (`publish.suites`), as `publish` runs them, under the OS
sandbox (`sandbox`): no network, an environment of what a test run needs and no credential (`proc.sealed_env`), Loom's secret store and
the user's login files unreadable, no other process's environment readable, writes only in the worktree (never its `.git`) and two
folders made for the call. It takes no param: the model neither picks the files nor the command. Its answer is the observation the
driver hands back (`loom.core.run`): `passed` is True only when pytest exited 0, its file is whole and at least one test passed, and
`reason` says why not. A call that cannot run the tests at all (no sandbox, git failing, a run over `TIMEOUT`) raises: a failed action,
never a pass or a fail of the tests. Nothing is copied to `publish.RESULTS`: the parent's own run is what its publish trusts.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.tools.mcp import CALL_TIMEOUT, MAX_RESULT_CHARS, WORKSPACE_TOKEN, McpServer

from . import proc, publish
from .proc import DevloopError

__all__ = [
    "PATH_ARGUMENTS", "SERVER", "TIMEOUT", "Confined", "PathRefused", "changed_paths", "confine", "files", "reference_command", "run_tests",
]

#: Each suite of one call is killed past this many seconds: shorter than publish's, since a model waits on it in a loop.
TIMEOUT = 600.0
#: How many changed paths one answer names (the count of all is always given).
SHOWN = 20


async def changed_paths(worktree: Path) -> list[str]:
    """Every path the worktree differs from HEAD by, staged or not, new files included, one entry for a rename's two ends. Sorted."""
    out = await proc.git("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", cwd=worktree)
    return sorted({entry[3:] for entry in out.split("\0") if len(entry) > 3})


async def run_tests(*, workspace: Path) -> dict[str, Any]:
    """Run the tests that cover `workspace`'s change and say what came of it. `workspace` is the unit's worktree, which the driver
    hands every `workspace: true` capability; a folder that is no git worktree is an error, not an empty change."""
    worktree = workspace.resolve()
    paths = await changed_paths(worktree)
    answer: dict[str, Any] = {"changed": paths[:SHOWN], "changed_total": len(paths)}
    runs = publish.suites(worktree, worktree.name, paths)
    if not runs:
        why = "nothing differs from HEAD, so no test covers it" if not paths else f"no test file covers the change ({len(paths)} path(s)): a unit lands on its tests"
        return {**answer, "ran": False, "passed": False, "tests": [], "count": 0, "skipped": 0, "reason": why}
    scratch = Path(tempfile.mkdtemp(prefix="devloop-"))  # outside every worktree
    try:
        ran = await publish.run_suites(None, worktree, worktree.name, runs, scratch, timeout=TIMEOUT, sealed=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return {**answer, "ran": True, "passed": ran.why is None, "tests": ran.tests, "count": ran.passed, "skipped": ran.skipped, "reason": ran.why}


#: The name of the reference MCP file server's program (`@modelcontextprotocol/server-filesystem`), as Bun links it.
SERVER = "mcp-server-filesystem"
#: The arguments of a file tool that name a file or a folder (`paths` holds a list of them).
PATH_ARGUMENTS = ("path", "source", "destination", "paths")


class PathRefused(DevloopError):
    """A path argument the worker may not reach: outside its worktree, or git's own folder. `str()` says which and why."""


def reference_command() -> tuple[str, ...]:
    """The command of the reference file server, for the worktree each call is handed: the server's program found on PATH now, run
    under Bun (a host with no Node cannot start the program's own `node` shebang). Not installed is an error that says how."""
    program = shutil.which(SERVER)
    if program is None:
        raise DevloopError(f"the reference MCP file server {SERVER!r} is not on PATH: install it with Bun (bun add -g @modelcontextprotocol/server-filesystem)")
    return ("bun", program, WORKSPACE_TOKEN)


def _refuse(root: Path, name: str, value: object) -> None:
    if not isinstance(value, str) or not value or "\0" in value:
        raise PathRefused(f"{name} {value!r} is not a path: it takes a non-empty text")
    if value == "~" or value.startswith("~/"):  # the server expands these to a home folder, which Loom's environment may not share
        raise PathRefused(f"{name} {value!r} starts with ~: give the path from the worktree's top folder")
    # Resolved as the server resolves it, the `..` first and the symlinks after: the file it touches is the one checked here.
    target = Path(os.path.realpath(os.path.normpath(os.path.join(root, value))))
    try:
        inside = target.relative_to(root)
    except ValueError:
        raise PathRefused(f"{name} {value!r} resolves to {target}, outside the worktree {root}: refused before the file server was called") from None
    if any(part.lower() == ".git" for part in inside.parts):  # (the lower case: a case-folding volume reaches `.git` as `.GIT`)
        raise PathRefused(f"{name} {value!r} is in git's own folder: Loom stages the change, the worker never touches git")


def confine(workspace: Path, arguments: Mapping[str, Any]) -> None:
    """Refuse the call unless every path in `arguments` is a file or folder of `workspace`, and not in its git folder."""
    root = Path(os.path.realpath(workspace))
    for name in PATH_ARGUMENTS:
        if name not in arguments:
            continue
        given = arguments[name]
        for value in given if name == "paths" and isinstance(given, list) else [given]:
            _refuse(root, name, value)


class Confined:
    """A tool server whose tools take file paths, held to the worktree each call is handed (see the module's words). ``Confined(command)``
    is declared where `McpServer` would be, and a bundle binds ``module:name.tool``. `command` is called each time a tool is resolved,
    when a registry is built, so the program is found then and never at import; `timeout` and `max_result` are `McpServer`'s. The bridge asks
    the server what it offers and refuses a tool it does not, at that build."""

    def __init__(self, command: Callable[[], Sequence[str]], *, timeout: float = CALL_TIMEOUT, max_result: int = MAX_RESULT_CHARS) -> None:
        self._command = command
        self._limits = {"timeout": timeout, "max_result": max_result}

    def __getattr__(self, tool: str) -> Callable[..., Awaitable[dict[str, Any]]]:
        if tool.startswith("_"):
            raise AttributeError(tool)
        served = getattr(McpServer(self._command(), **self._limits), tool)

        async def handler(*, workspace: str | Path, **arguments: Any) -> dict[str, Any]:
            confine(Path(workspace), arguments)
            return await served(workspace=workspace, **arguments)

        handler.__name__ = handler.__qualname__ = tool
        return handler


#: The worker's file tools: the reference server's, started in the worktree of each call.
files = Confined(reference_command)
