"""Agent API — the output seam.

Headless FastAPI service. `create_app` (`app.py`) is the uniform read surface
built so far: `/health`, `/info`, `/status`, over stored runtime state only.
The write surface (one generic discriminated `POST`), the
GraphQL-shaped observation/report query layer, and WebSocket streaming are
DESIGN.md §12's remaining, unbuilt pieces — deferred. UIs are clients.
See DESIGN.md §12.

`create_app` is exposed lazily (PEP 562 `__getattr__`) rather than imported at
package scope: `fastapi`/`uvicorn[standard]` are `sys_platform != 'ios'` in
pyproject.toml (ADR 0012 §1 — an iOS host never starts this server, and no iOS build
of uvicorn's compiled speed-ups exists), so `import loom.api` itself must not
require them. That keeps `python -m loom.api` reaching `__main__.py`'s own
guarded import on a host without them, instead of dying here with a traceback.
"""

from __future__ import annotations

from typing import Any

__all__ = ["create_app"]


def __getattr__(name: str) -> Any:
    if name == "create_app":
        from .app import create_app

        return create_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
