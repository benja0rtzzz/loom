"""loom_devloop: the dev loop's own capability handlers.

The loop (`tests/bundles/bundle.devloop.yaml` and the two children beside it) composes what
Loom already has: a parent that governs one goal by the module routine, workers and reviewers
as `agents:` children, and the doors (`scripts/pr-open.sh`, `scripts/pr-land.sh`) that publish
and hold. Domain logic stays out of the core (CLAUDE.md "Core or bundle?"), so the handlers its
bundles name live here, beside `loom_example` and `loom_finance`:

- `worker.work` and `reviewer.judge` run a Claude Code harness in a worktree and report to the parent;
- `publish.publish` and `hold.hold` run the doors from the checkout Loom was started in; `publish` runs a unit's covering tests (a
  worker's code) first, under the OS sandbox of `sandbox`;
- `native.files` and `native.run_tests` are the native worker's tools (`bundle.native-coder.yaml`): the reference MCP file server's, held to a worktree, and the covering tests.

`records` is the one definition of what the loop keeps in the parent's log.
"""
