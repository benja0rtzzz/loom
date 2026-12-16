# 0014 — Content kinds: every path has one kind, every kind a bound

**Decision.** Every tracked path belongs to exactly one kind in `kinds.toml`, and every kind is
bounded by a budget, a required shape or a generator, so nothing an agent writes grows unchecked.

1. **One kind per path.** A path matching no kind, or two, refuses the commit, so no two bounds disagree about it.
2. **Every kind is bounded.** A kind sets a budget, a required shape or a generator whose output is compared with the file. A kind that checks nothing is refused: an unbounded kind is a sink.
3. **Budgets only ratchet.** A file may shrink freely; a limit is never raised to make room. It grows only by a `kinds.toml` edit held for the maintainer (`scripts/danger.py`). Numbers live in the manifest, never in an ADR or a script.
4. **One checker reads the manifest** (`scripts/kinds.py`), at pre-commit, in the suite and at landing, so a budget and its file move together.
5. **The checkout is clean.** Untracked or ignored paths outside the allowlist block ending a turn and landing. Tracked edits are not this rule's business.
6. **Agent memory carries caps** (`scripts/agent_hooks.py`): a memory write that breaks the index or per-memory caps is denied, so memory cannot become an unbounded store.
7. **Staleness is flagged, never deleted.** A memory naming a path the checkout lacks is reported to the agent, and only its owner decides.

**Verify.** `tests/test_kinds.py::test_a_path_with_no_kind_is_refused`,
`tests/test_kinds.py::test_a_path_in_two_kinds_is_refused`,
`tests/test_kinds.py::test_malformed_manifest_is_refused`,
`tests/test_kinds.py::test_a_total_is_a_kind_wide_budget`,
`tests/test_hooks.py::test_pre_commit_budget_grows_by_manifest`,
`tests/test_danger.py::test_a_hold_is_a_decision_question`,
`tests/test_kinds.py::test_the_tree_keeps_its_manifest`,
`tests/test_kinds.py::test_the_old_caps_live_in_the_manifest`,
`tests/test_land_door.py::test_stray_and_dirty_name_their_paths`,
`tests/test_agent_hooks.py::test_stop_blocks_on_a_stray_file`,
`tests/test_agent_hooks.py::test_stop_blocks_once`,
`tests/test_agent_hooks.py::test_memory_write_caps`,
`tests/test_agent_hooks.py::test_stale_flags_what_the_checkout_lacks`.
