# 0015 — How Loom's development lands: one local commit per goal, one review where it matters

**Decision.** A goal lands as one commit on local main, through no PR and pushed by no agent; one review flags its critical parts, a second coder fixes them, and the maintainer pushes after the demo.

1. **One local commit.** Units commit onto a local goal branch; landing runs the suite and folds it into one main commit; a post-demo fix replaces it while unpushed (`docs/protocols/module-routine.md`).
2. **One review, once, at the goal's end,** of the parts the governor picks from scope and `scripts/danger.py`; it edits nothing, and the rest lands on its tests.
3. **The maintainer gets only decisions and the demo,** each a yes/no sentence; their push accepts.

**Why.** Fixes traced to 1 of 45 commits with no feature, contracts/config or churn, against 11 of 19 with a feature over contracts, config or churned files (SZZ over 111 commits, `scripts/danger-fit.json`); a local goal stays amendable.

**Verify.** `tests/test_goal_docs.py::test_one_local_commit_per_goal`,
`tests/test_goal_docs.py::test_review_runs_once_at_goal_end`,
`tests/test_goal_docs.py::test_the_triggers_are_the_classes`,
`tests/test_goal_docs.py::test_the_maintainer_gets_decisions_only`,
`tests/test_goal_docs.py::test_the_adr_evidence_is_the_fit`,
`tests/test_goal_docs.py::test_no_text_keeps_the_retired_flow`.
