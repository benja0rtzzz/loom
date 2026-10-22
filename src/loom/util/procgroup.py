"""Ending a program a call started, and everything that program started, when the call ends early.

A call that starts a program (`run_claude`, `run_codex`, the dev loop's `proc.run`) starts it in a process group of its
own (`start_new_session=True`) and ends it with `end_group` when the call times out or is cancelled (a child reaped
mid-call): killing only the program would leave a descendant holding its pipes, and asyncio's `Process.wait()` returns
only once the pipes are closed, so the cancel would stall until that descendant ended on its own.
"""

from __future__ import annotations

import asyncio
import os
import signal

__all__ = ["end_group"]


async def end_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the process group `proc` leads and wait for `proc`. Killed before it is waited for, so its pid is still its own."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:  # the group is already gone
        pass
    await proc.wait()
