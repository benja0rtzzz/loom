# 0014 — Content kinds: every path has one kind, every kind a bound

**Decision.** Every tracked path belongs to exactly one kind in `kinds.toml`, and every kind is
bounded by a budget, a required shape or a generator, so nothing an agent writes grows unchecked.

1. **One kind per path.** A tracked path matches exactly one kind's globs; none, or two, refuses
   the commit, so no content sits outside a bound and no two bounds disagree about it.
2. **Every kind is bounded.** A kind sets a per-file and total budget, a required shape
   (patterns, frontmatter, a docstring cap, a test-name cap) or a generator whose output is
   compared with the file. The manifest loader refuses a kind that checks nothing: an unbounded
   kind is a sink.
3. **Budgets only ratchet.** Each starts at the measured size; a file may shrink freely; a limit
   is never raised to make room: it grows by a `kinds.toml` edit in that commit, held for the
   maintainer by `scripts/danger.py`. Numbers live in the manifest, never in an ADR or a script:
   one place to read, one to argue with.
4. **One checker reads the manifest.** `scripts/kinds.py` serves pre-commit (the staged blobs
   against the manifest the commit carries, so a budget and its file move together), the suite
   (the whole tree) and the landing door. A commit holds staged files to their kind; legacy
   content over budget waits until it is next staged.
5. **The checkout is clean.** Untracked or ignored paths outside `[tree]`'s allowlist block ending
   a turn (the Stop hook, once per stop, never in a loop) and block landing from the main
   checkout. Tracked edits are not this rule's business.
6. **Agent memory carries caps.** `scripts/agent_hooks.py` denies a write under
   `~/.claude/projects/*/memory/` that leaves the index over `[memory]`'s lines or line length, or
   a memory over its words or without its frontmatter, so memory cannot become the unbounded
   store the repo no longer allows.
7. **Staleness is flagged, never deleted.** At session start each memory naming a repo path,
   script or flag the checkout lacks is reported to the agent, which decides: a memory may name
   another repo, and only its owner knows.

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
