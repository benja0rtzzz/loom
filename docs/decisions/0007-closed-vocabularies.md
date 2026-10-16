# 0007 — Closed vocabularies: configuration expresses behavior as structure

**Decision.** Loom configuration is correct by construction: intent lives in structure that cannot
express the violation, never in code that checks for it afterwards, so every schema, config or
pipeline change first asks whether a violation can be made unwritable instead of detected, trying
the three levels below in order.

1. **Type level: the illegal state has no spelling.** A child's approval override is typed
   `parent|human|deny`, so `auto`, the worst widening, cannot be written. Child aliases are `dict`
   keys, so a duplicate alias cannot be written. A `dangerous` capability rejects `auto` and
   `parent` at load. Removing a state is cheap at design time and impossible to forget; a runtime
   check invites the one path that skips it.
2. **Algebra level: operations only move in the safe direction.** A parent's `extra_condition`
   AND-composes with the child capability's own condition, so composition can only tighten; spawn
   depth min-composes down the lineage, so a child never out-permissions its parent; the executor
   executes only on literal `ApprovalMode.auto`, so a mode added later can never widen what
   auto-executes.
3. **Mechanism level: a rule stated twice becomes a hook, test or type.** Agents-never-commit is a
   git hook, the commit-message shape is `.githooks/commit-msg`, and the handler import-boundary
   test lands in the same commit as the handler-context seam. Checks drift, get bypassed and must be
   re-remembered at every call site; structure cannot. CLAUDE.md's "Mechanism or instruction?"
   discriminator is this level.
4. **Knobs are closed enums,** never free strings and never booleans that will grow a third state.
   Growth is additive (ADR 0002), and a value is added only when a real consumer defines its
   meaning. Instances: `ApprovalMode` (ordered `auto < parent < human < deny`) and `AuditPayloads`.
   A security or correctness review then reads declarations (the bundle YAML, the enums), not code
   paths.
5. **Every knob's decision text names its non-knobs,** what can never be configured away. The audit
   checkpoint trail and token-usage capture are never knobs (`AuditConfig`): a config that could
   silently drop the safety record must be unrepresentable.
6. **Recording surfaces share one policy shape.** `payloads` and `archive_after` live on `audit`;
   when a second surface (stats) needs them, the pair graduates into one reusable model rather than
   a second vocabulary, and the observation store's retention is the third customer.
   `payloads: custom` takes a `keep:` list from the surface's closed payload-column vocabulary,
   which omits the non-knobs, so the safety record cannot be spelled away; `custom` and `keep`
   require each other. `full` is the whole vocabulary and floats with it; a `keep:` list is pinned
   to its columns, so one naming every current column is not `full`. `lean` is each surface's
   curated middle, defined when the surface lands (audit: metadata, no model text; stats: derived
   scalars, no vectors), never the empty selection.
7. A bundle field is honored by a runtime reader or refused at load with a reason naming the field; it never validates and does nothing.

**Verify.** `tests/test_contracts.py::test_child_approval_cannot_express_auto`,
`tests/test_contracts.py::test_dangerous_cap_never_parent`,
`tests/test_executor.py::test_parent_pends_handler_not_run`,
`tests/test_handler_import_boundary.py::test_handler_imports_no_storage`,
`tests/test_executor.py::test_non_knobs_same_across_policies`,
`tests/test_contracts.py::test_audit_custom_payloads_requires_keep`,
`tests/test_contracts.py::test_audit_keep_every_column_legal`,
`tests/test_refusals.py::test_unhonored_spelling_refused`,
`tests/test_refusals.py::test_honored_neighbours_still_load`.
