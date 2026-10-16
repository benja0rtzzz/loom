# Lane: connectors — packages that consume Loom

**Goal:** Loom-approved adapters and inference providers that a host installs
next to Loom, each seam with its conformance kit. The core never depends on
one or ships one (`connectors/CLAUDE.md`).

**Scope:** `connectors/`, each member's own `tests/`.
**Restriction:** open, except these. The Gmail adapter's `adapter.py` and `errors.py`
and apple-fm's `native/` are reviewed; the two charters (`connectors/adapters/CHARTER.md`,
`connectors/providers/CHARTER.md`) and `connectors/CLAUDE.md` ask the maintainer (decision text),
and so does an added Google OAuth scope or Apple signing setting (new access).
`scripts/danger.py` classes the paths; this line only names them.
**Done when:** every member's suite passes through `uv run --offline --package
<member>`, and a plain `uv sync` installs no member.
