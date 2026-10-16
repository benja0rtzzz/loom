"""``write_alert`` — the finance demo's gated ``write_budget_alert``
capability binds ``handler: "loom_finance.actions:write_alert"``: a
handler-less capability fails ``Registry.validate()`` before the human gate is
ever consulted (``loom/safety/registry.py``), so the demo needs one real,
importable callable — not a general filesystem tool, this one function.

Scoped self-write (CLAUDE.md "Loom is a tenant ... it touches only what it
created"). The capability declares ``workspace: true`` (see
``tests/bundles/bundle.finance.yaml``), so Loom hands the handler its own
folder and the model fills only ``message``: no path is ever proposed, so
there is nothing to confine. An existing alert is never overwritten.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

__all__ = ["ALERT_FILENAME", "AlertAlreadyExists", "write_alert"]

ALERT_FILENAME = "demo-budget-alert"


class AlertAlreadyExists(FileExistsError):
    """The alert file already exists in the workspace; this handler never overwrites."""


def write_alert(*, message: str, workspace: Path) -> dict[str, Any]:
    """Write ``message`` (text) to ``workspace/demo-budget-alert``. Returns a
    small JSON-serializable dict: ``{"path": <str>, "bytes_written": <int>}``.

    ``workspace`` is the folder Loom created for this capability
    (``Capability.workspace``, ADR 0008 §1); the handler never decides where it is.
    Raises ``AlertAlreadyExists`` if the target already exists — this handler
    never silently overwrites a prior alert.
    """
    target = workspace / ALERT_FILENAME
    if target.exists():
        raise AlertAlreadyExists(f"{target} already exists; refusing to overwrite")

    data = message.encode("utf-8")
    target.write_bytes(data)
    return {"path": str(target), "bytes_written": len(data)}
