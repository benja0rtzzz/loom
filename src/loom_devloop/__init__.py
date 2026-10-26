"""loom_devloop: the dev loop's own capability handlers.

The loop (`tests/bundles/bundle.devloop.yaml` and the two children beside it) composes what Loom already has: a parent that
governs one goal by the module routine, workers and reviewers as `agents:` children, and the doors (`scripts/unit.sh`,
`scripts/land.sh`) that commit a unit onto the goal's local branch and land the goal on local main. Nothing is pushed.
Domain logic stays out of the core (CLAUDE.md "Core or bundle?"), so the handlers its bundles name live here, beside
`loom_example` and `loom_finance`:

- `worker.work` runs a Claude Code harness in a worktree and reports to the parent; a bounce is a fresh worker;
- `reviewer.judge` is the goal's one review, over its critical units, in a scratch copy of the goal branch's tree;
- `publish.publish` and `hold.hold` run the doors from the checkout Loom was started in (`hold` lands the goal);
- `native.files` and `native.run_tests` are the native worker's tools (`bundle.native-coder.yaml`).

`records` is the one definition of what the loop keeps in the parent's log.
"""
