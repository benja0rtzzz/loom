"""The OS sandbox a worker's code runs under when Loom runs it: no network, writes only where it is given.

`publish` runs the unit's covering tests, and those tests are the worker's code. Run as Loom's own process they could reach what Loom
reaches: the parent's Agent API (Loom's approve route takes its actor from the request body with no auth yet, so a caller could release
its own parent's held proposals) and the results the parent trusts. So they run under the same OS sandbox the Claude Code harness is
bound by (`loom.harness.claude_code`: `sandbox-exec` on macOS, probed the same way): the network denied, loopback included, and every
write refused except in the places `confine` is given. A platform with no verified sandbox runs no worker's test: the run is refused,
never made unconfined.

The profile is a string handed to `sandbox-exec -p`; `PREFIX` and `CHECK` are the two things a test of the loop replaces (a stand-in
that applies nothing), exactly as the harness's `sandbox_check` is. A caller may also name places inside the writable ones that stay
read-only (a worktree's own git, as the Claude Code bound has it), places that are neither read nor written (`credential_places`), and
the other processes of the machine hidden (`private_processes`).
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from loom.harness.claude_code import SANDBOX_CHECKS
from loom.secrets.file_backend import DEFAULT_SECRETS_DIR

from .proc import DevloopError

__all__ = ["CHECK", "PREFIX", "confine", "credential_places", "profile"]

#: Per platform, what goes before the profile text and the argv it confines. Only macOS has a sandbox verified for this.
PREFIXES: dict[str, tuple[str, ...]] = {"darwin": ("/usr/bin/sandbox-exec", "-p")}
PREFIX: tuple[str, ...] | None = PREFIXES.get(sys.platform)
#: The command that proves the sandbox can be applied here (the harness's own, so one answer for both).
CHECK: Sequence[str] | None = SANDBOX_CHECKS.get(sys.platform)

_DEVICES = ("/dev/null", "/dev/tty", "/dev/dtracehelper", "/dev/stdout", "/dev/stderr")
_PROBE_TIMEOUT = 60.0
#: The user's login material under their home, beside Loom's own secret store: what a worker's code has no business reading.
_HOME_SECRETS = (".ssh", ".gnupg", ".aws", ".config/gh", ".netrc", ".git-credentials")


def _subpaths(places: Sequence[Path]) -> str:
    """`places` as profile terms, by their resolved paths (which is how the OS matches)."""
    terms = []
    for place in places:
        where = str(Path(place).resolve())
        if '"' in where or "\\" in where or "\n" in where:
            raise DevloopError(f"{where!r} cannot be named in a sandbox profile")
        terms.append(f'(subpath "{where}")')
    return " ".join(terms)


#: What `private_processes` adds. Another process's environment (Loom's own holds the provider's key) is read through `ps -E`, which asks
#: the kernel for `kern.procargs2`: that sysctl is denied by name (the OS cannot tell whose, so a process cannot read its own through it
#: either), and the process-info calls on any other process are denied. `process-info-codesignature` stays allowed, as every Apple
#: profile that denies the rest allows it: it tells of a signature, not of a process.
_PRIVATE_PROCESSES = (
    '(deny process-info* (target others))\n(allow process-info-codesignature)\n'
    '(deny sysctl-read (sysctl-name "kern.procargs" "kern.procargs2"))\n'
)


def profile(
    writable: Sequence[Path], *, read_only: Sequence[Path] = (), unreadable: Sequence[Path] = (), private_processes: bool = False,
) -> str:
    """The sandbox profile: everything is allowed except the network and file writes, and a file write is allowed in the folders
    given and on the terminal devices. After those, so that they win: `read_only` places (inside a writable one) stay unwritable,
    `unreadable` places are neither read nor written, and with `private_processes` no other process can be inspected."""
    devices = " ".join(f'(literal "{device}")' for device in _DEVICES)
    text = "(version 1)\n(allow default)\n(deny network*)\n(deny file-write*)\n" + f"(allow file-write* {devices} {_subpaths(writable)})\n"
    if read_only:
        text += f"(deny file-write* {_subpaths(read_only)})\n"
    if unreadable:
        text += f"(deny file-read* file-write* {_subpaths(unreadable)})\n"
    return text + (_PRIVATE_PROCESSES if private_processes else "")


def credential_places() -> list[Path]:
    """What a worker's code must not read: Loom's secret store (`FileSecretBackend`'s default, in the folder Loom was started in) and
    the user's login material under their home (`_HOME_SECRETS`)."""
    return [Path.cwd() / DEFAULT_SECRETS_DIR, *(Path.home() / name for name in _HOME_SECRETS)]


async def _check() -> None:
    if PREFIX is None or CHECK is None:
        raise DevloopError(f"no verified sandbox for platform {sys.platform!r}: a worker's tests are not run unconfined")
    try:
        proc = await asyncio.create_subprocess_exec(
            *CHECK, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=_PROBE_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        raise DevloopError(f"the OS sandbox check {CHECK[0]!r} did not run ({exc!r}): a worker's tests are not run unconfined") from exc
    if proc.returncode != 0:
        tail = " | ".join(err.decode(errors="replace").strip().splitlines()[-3:]) or "<no stderr>"
        raise DevloopError(f"the OS sandbox cannot be applied here (exit {proc.returncode}: {tail}): a worker's tests are not run unconfined")


async def confine(
    argv: Sequence[str | Path], *, writable: Sequence[Path], read_only: Sequence[Path] = (), unreadable: Sequence[Path] = (),
    private_processes: bool = False,
) -> list[str]:
    """`argv` wrapped to run under the sandbox, writing only in `writable` (less `read_only`), reading nothing of `unreadable` and, with
    `private_processes`, inspecting no other process. `DevloopError` when the sandbox cannot be applied here."""
    await _check()
    assert PREFIX is not None
    return [*PREFIX, profile(writable, read_only=read_only, unreadable=unreadable, private_processes=private_processes), *map(str, argv)]


def uv_cache() -> Path | None:
    """The folder uv keeps its cache in, which a `uv run` writes to (None when it has none yet)."""
    found = Path(os.environ["UV_CACHE_DIR"]) if os.environ.get("UV_CACHE_DIR") else Path.home() / ".cache" / "uv"
    return found if found.is_dir() else None
