# Lane: safety — restricted

**Goal:** nothing un-validated executes, and every declared safety behavior —
approval, limits, notifications — is honored end to end (DESIGN.md §6, §9).

**Scope:** `src/loom/safety/`, `src/loom/secrets/`, their tests.
**Restriction:** `safety/` is reviewed; `secrets/` asks the maintainer (new access).
**Known inputs:** the notification sink as a process protocol (ADR 0010 §3);
notifications and approval rows (ADR 0007 §7).
**Done when:** every capability path is validate → approve → execute with a
test per refusal branch, and emitted notifications reach a declared sink.
