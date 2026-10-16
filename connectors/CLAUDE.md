# connectors

Packages that consume Loom: approved adapters (`adapters/`) and inference
providers (`providers/`). They depend on Loom; Loom never depends on them.
**Loom's ADRs bind every package here, never the reverse:** nothing under
`src/loom/` or `docs/decisions/` names this directory or a charter, and the
core imports no member (`tests/test_connectors.py`).

The root `CLAUDE.md` binds here in full. This file adds only what differs.

## Charters

- `adapters/CHARTER.md` and `providers/CHARTER.md` hold each seam's own
  decisions: its two kinds, a Loom-free kit, members that name `loom` bare.
  A charter is not an ADR: it binds only its own directory and is cited only
  from code inside `connectors/`.

## Conventions

- One uv workspace with the core. Each package is its own member
  (`connectors/<kind>/<name>/`), never a subpackage of another, and versions
  on its own. The root `pyproject.toml`'s member globs find a new one; its
  `[tool.uv.sources]` names each member `{ workspace = true }`.
- The core never depends on a member and its wheel never ships one, so a
  plain `uv sync` stays light: a member's dependencies arrive only through
  `--package <member>`.
- A member names `loom` bare in `[project.dependencies]`: the host app pins
  Loom, libraries don't. Kits and reference members never import Loom.
- Members built for an iOS host (`adapters/gmail`, `providers/apple-fm`)
  keep every server-only package out of their iOS resolution
  (`tests/test_ios_lockfile.py`).

## Commands

- A member's suite: `uv run --offline --package <member> pytest
  connectors/<kind>/<name>/tests`. The root suite never collects these.
- A kit against one tap or bridge: `adapters/kit/README.md`,
  `providers/kit/README.md`.

## Review

The core's routine (`docs/protocols/module-routine.md`) in the
`docs/modules/connectors.md` lane; `scripts/danger.py` classes it.
