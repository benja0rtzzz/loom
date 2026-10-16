"""Small, genuinely-shared helpers with no domain content of their own.

Grows only when a *second* call site appears for a new domain (CLAUDE.md
"reuse over rebuild" + "machinery earns its place at the second call site").
Do not add `util/string.py`, `util/collections.py`, or similar — the stdlib
already covers those, and an empty utility module is an invitation to fill it
with thin wrappers.
"""

from __future__ import annotations
