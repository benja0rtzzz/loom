# Lane: api — the output seam

**Goal:** the headless agent API covers DESIGN.md §12 — every read and
lifecycle action a client needs, over HTTP/WebSocket. UIs stay clients;
nothing UI-shaped enters the core.

**Scope:** `src/loom/api/`, its tests.
**Restriction:** open.
**Done when:** each §12 endpoint exists with a test over the same SQLite
file `python -m loom.core` writes.
