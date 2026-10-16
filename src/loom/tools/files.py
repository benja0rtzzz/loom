"""``write_text_file`` — the demo's gated `draft_overspend_alert` capability
binds `handler: "loom.tools.files:write_text_file"`: a handler-less capability
fails `Registry.validate()` before the human gate is ever consulted, so the
demo needs one real, importable callable — not a general filesystem tool
surface, this one function.

Tenancy is enforced here, not trusted from the bundle (CLAUDE.md: "Loom is a
tenant, not an admin: it touches only what it created"). The capability
declares ``workspace: true`` (ADR 0008 §1): Loom hands the handler a folder it
made, so no folder arrives from the model's params or the bundle. ``filename``
is still model-chosen, so every ``filename`` is checked before any I/O
happens — a bare name only: no separator, no ``.`` or ``..``, no absolute
path. Refused loudly, never silently sanitized. Nothing outside the workspace
is ever touched, and an existing target is never overwritten.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..errors import LoomError


class FileToolError(LoomError):
    """Base for this module's own errors."""


class PathEscapesDirectory(FileToolError):
    """``filename`` is not a bare name confined to the ``workspace``."""


class FileAlreadyExists(FileToolError):
    """The resolved target already exists; this tool never overwrites."""


def write_text_file(*, filename: str, content: str, workspace: Path) -> dict[str, Any]:
    """Write ``content`` (text) to ``workspace/filename``. Returns a small
    JSON-serializable dict: ``{"path": <str>, "bytes_written": <int>}``.

    ``workspace`` is the folder Loom created for this capability
    (``Capability.workspace``); the handler never decides where it is and
    creates nothing itself.

    Raises ``PathEscapesDirectory`` if ``filename`` is empty, ``.``/``..``,
    absolute, or contains a path separator — checked before any filesystem
    access. Raises ``FileAlreadyExists`` if the resolved target is already
    there — the caller picks a new name (e.g. one that embeds a timestamp or
    proposal id) rather than silently clobbering a prior write.
    """
    if (
        not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or os.path.isabs(filename)
    ):
        raise PathEscapesDirectory(
            f"filename {filename!r} must be a bare name confined to the workspace "
            "(no separators, no '.', no '..', no absolute path)"
        )

    target = workspace / filename

    if target.exists():
        raise FileAlreadyExists(f"{target} already exists; refusing to overwrite")

    data = content.encode("utf-8")
    target.write_bytes(data)
    return {"path": str(target), "bytes_written": len(data)}
