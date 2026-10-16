"""Whether this Python can actually start a subprocess -- the capability
Singer taps and the `codex-cli`/`claude-cli` inference providers need. Reads
CPython's own answer (`subprocess._can_fork_exec`) rather than spawning one
to find out: a real spawn risks launching
the *embedding host's own binary* when `sys.executable` is the host app, has
no bound on how long a loaded machine takes, and an uncaught
`TimeoutExpired` would turn a slow spawn into a crash -- a capability probe
must have no side effects. `_can_fork_exec` is exactly the flag CPython's own
`Popen.__init__` checks before raising `OSError(errno.ENOTSUP, ...)` on a
platform without fork/exec (verified against 3.14.5's `subprocess.py`:
iOS/tvOS/watchOS/emscripten/wasi) -- never a platform-name comparison here
(ADR 0012 §2). `getattr(..., True)` fail-opens if a future CPython renames or
drops it; `tests/test_host_declarations.py` pins its presence so a rename
fails loudly, not silently. Tests inject the answer by monkeypatching
`can_start_processes` directly (`config/preflight.py::_can_import`'s idiom).
"""

from __future__ import annotations

import subprocess


def can_start_processes() -> bool:
    return getattr(subprocess, "_can_fork_exec", True)
