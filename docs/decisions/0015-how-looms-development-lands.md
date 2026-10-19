# 0015 — How Loom's development lands: one PR per goal, review by risk

**Decision.** A goal lands as one squash-merged PR of single-commit units; code reads each unit's risk, so a blind review runs once and only where the diff calls for it; the maintainer judges direction, never code.

1. **One PR per goal, squash-merged.** It opens when every line is ticked, and lands as one commit carrying its description (`docs/protocols/module-routine.md`).
2. **A unit lands on its tests** unless code reads a review trigger (`scripts/danger.py`): then one review, never repeated, and the referee layer always, because a checker's bug fails silently.
3. **The maintainer gets only decisions,** each a yes/no sentence (`scripts/danger.py` holds them), never code to read.

**Why.** A later fix traced back to 1 of 45 commits with no feature, contracts/config or churn, against 11 of 19 with a feature over contracts, config or churned files (SZZ over 111 commits, `scripts/danger-fit.json`); a review costs 30-60 minutes (the governor's observation).

**Verify.** `tests/test_goal_docs.py::test_one_pr_per_goal_squash_merged`,
`tests/test_goal_docs.py::test_review_runs_on_a_trigger_once`,
`tests/test_goal_docs.py::test_the_triggers_are_the_classes`,
`tests/test_goal_docs.py::test_the_maintainer_gets_decisions_only`,
`tests/test_goal_docs.py::test_the_adr_evidence_is_the_fit`,
`tests/test_goal_docs.py::test_no_text_keeps_the_retired_flow`.
