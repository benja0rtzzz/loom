# 0007 — Closed vocabularies: configuration expresses behavior as structure

**Decision.** Loom configuration is correct by construction: intent lives in structure that cannot
express the violation, never in code that checks for it afterwards, so every schema, config or
pipeline change first asks whether a violation can be made unwritable instead of detected, trying
the three levels below in order.

1. **Type level: the illegal state has no spelling.** A child's approval override is typed `parent|human|deny`, so `auto` cannot be written. A runtime check invites the one path that skips it.
2. **Algebra level: operations only move in the safe direction.** Composition can only tighten, a child never out-permissions its parent, and a mode added later can never widen what auto-executes.
3. **Mechanism level: a rule stated twice becomes a hook, test or type.** Checks drift and get bypassed; structure does not. This is CLAUDE.md's "Mechanism or instruction?" discriminator.
4. **Knobs are closed enums,** never free strings or booleans that will grow a third state. Growth is additive (ADR 0002), and a value is added only when a real consumer defines its meaning.
5. **Every knob's decision names its non-knobs:** what can never be configured away. The audit checkpoint trail and token-usage capture are never knobs, so a config cannot silently drop the safety record.
6. **Recording surfaces share one policy shape.** A second surface reuses the `payloads`/`archive_after` model rather than a second vocabulary. A `keep:` list omits the non-knobs, so the safety record cannot be spelled away.
7. **A bundle field is honored by a runtime reader or refused at load** with a reason naming the field; it never validates and does nothing.

**Verify.** `tests/test_contracts.py::test_child_approval_cannot_express_auto`,
`tests/test_contracts.py::test_dangerous_cap_never_parent`,
`tests/test_executor.py::test_parent_pends_handler_not_run`,
`tests/test_handler_import_boundary.py::test_handler_imports_no_storage`,
`tests/test_executor.py::test_non_knobs_same_across_policies`,
`tests/test_contracts.py::test_audit_custom_payloads_requires_keep`,
`tests/test_contracts.py::test_audit_keep_every_column_legal`,
`tests/test_refusals.py::test_unhonored_spelling_refused`,
`tests/test_refusals.py::test_honored_neighbours_still_load`.
