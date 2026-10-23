"""Render the launchd heartbeat plist for one bundle — the external scheduler's reader.

Loom never schedules in-process (DESIGN.md §5); launchd's ``StartInterval`` is the
cadence. This derives it from ``goal.evaluate_every`` so the bundle, not a hand-edited
integer, owns the cadence. The tracked sample ``deploy/launchd/com.loom.core.plist``
is the template (one source of truth for the job's shape); only bundle-derived values
are filled — the machine-derived placeholders stay for ``deploy/launchd/README.md``.
No adapter has a cadence of its own: one job runs the whole cycle and polls each adapter once,
so ``evaluate_every`` alone sets how often (``adapters[].trigger.interval`` is refused at load).
"""

from __future__ import annotations

import plistlib
import re
from pathlib import Path

from ..contracts.bundle import Bundle
from ..contracts.duration import parse_duration

CORE_TEMPLATE = Path(__file__).resolve().parents[3] / "deploy" / "launchd" / "com.loom.core.plist"

_START_INTERVAL = re.compile(r"(<key>StartInterval</key>\s*<integer>)\d+(</integer>)")
_PLIST_OPEN = "<plist version=\"1.0\">"


def start_interval_seconds(bundle: Bundle) -> int:
    """``goal.evaluate_every`` in whole seconds (Duration's finest unit is ``s``)."""
    return int(parse_duration(bundle.goal.evaluate_every).total_seconds())


def _xml_comment_safe(text: str) -> str:
    # `--` is illegal inside an XML comment; a bundle/adapter name must not break the plist.
    return text.replace("--", "- -")


def render_core_plist(bundle: Bundle, bundle_path: str | Path, template: Path = CORE_TEMPLATE) -> str:
    """The core heartbeat plist for ``bundle``: StartInterval = ``evaluate_every`` in
    seconds, ``__BUNDLE_YAML__`` = the bundle's absolute path. Raises if the template
    no longer has exactly one StartInterval to fill (a silently unfilled cadence would
    be the very bug this renderer exists to remove)."""
    text = template.read_text()
    seconds = start_interval_seconds(bundle)
    text, n = _START_INTERVAL.subn(rf"\g<1>{seconds}\g<2>", text)
    if n != 1:
        raise ValueError(f"{template}: expected exactly one StartInterval, found {n}")
    text = text.replace("__BUNDLE_YAML__", str(Path(bundle_path).resolve()))
    note = (
        f"  Rendered for bundle {bundle.name!r}: StartInterval = goal.evaluate_every "
        f"({bundle.goal.evaluate_every}) = {seconds}s."
    )
    comment = "<!--\n" + _xml_comment_safe(note) + "\n-->\n"
    if _PLIST_OPEN not in text:
        raise ValueError(f"{template}: no {_PLIST_OPEN} element to annotate")
    text = text.replace(_PLIST_OPEN, comment + _PLIST_OPEN, 1)
    plistlib.loads(text.encode())  # the rendered file must still be a valid plist
    return text
