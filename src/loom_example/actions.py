"""``append_note`` — the reference bundle's implemented capability handler.

``tests/bundles/bundle.reference.yaml`` also declares ``merge_patrons``
(unimplemented; reference-only, out of this package's scope — mirrors the
original tracer bundle's own implemented/unimplemented split).

Scoped self-write (CLAUDE.md "Loom is a tenant, not an admin"): every call
appends one JSON-lines record to a file in the capability's ``workspace``, the
folder Loom made for it (``Capability.workspace``, ADR 0008 §1), named by
``patron_id``. No folder comes from the environment or the model. ``patron_id``
is model-supplied (a proposal param), so it is validated twice: the bundle's
``params_schema`` pattern is the "nothing un-validated executes" boundary, and
``_safe_component`` is defense in depth for any caller that skips it — both
reject anything but a plain path component.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = ["append_note"]


def _safe_component(patron_id: str) -> str:
    """``patron_id`` as a bare filename stem, or raise ``ValueError``.
    Interior guard (CLAUDE.md "fail loudly inside"): rejects anything that
    isn't a plain single path component — empty, ``.``/``..``, containing
    ``os.sep``/``os.altsep``, or a null byte — so ``../..`` or an absolute
    path can never escape the workspace, regardless of what the caller
    validated upstream."""
    if (
        not patron_id
        or patron_id in (".", "..")
        or "\x00" in patron_id
        or os.sep in patron_id
        or (os.altsep is not None and os.altsep in patron_id)
        or Path(patron_id).name != patron_id
    ):
        raise ValueError(
            f"patron_id {patron_id!r} is not a plain single path "
            "component — refusing to use it in a file path"
        )
    return patron_id


def append_note(patron_id: str, note: str, *, workspace: Path) -> dict[str, Any]:
    """The ``append_note`` ``Capability`` handler. Appends
    ``{ts, patron_id, note}`` as one JSON line to
    ``<workspace>/<patron_id>.jsonl``, creating the file on first write
    (Loom already made ``workspace``). Returns the written record plus its
    path so a caller (or a test) can verify the write without re-parsing the
    file. Raises ``ValueError`` (contained by ``Executor.run()`` as a
    ``handler_error``) if ``patron_id`` isn't a safe path component — see
    ``_safe_component``."""
    safe_id = _safe_component(patron_id)
    path = workspace / f"{safe_id}.jsonl"
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "patron_id": patron_id,
        "note": note,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    return {"path": str(path), **record}
