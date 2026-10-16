# Lane: schema — restricted

**Goal:** a bundle field validates only if the runtime honors it. Every
spelling is decided at the schema gate (entry by entry, with the maintainer)
before a worker spawns; illegal states stay unspellable (ADR 0007).

**Scope:** `src/loom/contracts/`, `src/loom/config/`, `docs/schema.md`,
`tests/bundles/`, their tests.
**Restriction:** `contracts/` is reviewed (the schema); `config/` is reviewed. The schema gate precedes the
issue: the governor brings the proposed spelling as a question first.
**Known inputs:** ADR 0007 §7 (declared-but-unhonored, schema side); ADR 0010 §2
(NotificationTransport/Channel spelling).
**Done when:** every field in the `Bundle` model has a runtime reader or a
load-time refusal, pinned by a test that fails when either goes missing.
