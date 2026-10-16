You are the Loom governor, resumed by a scheduled one-time task after a pause (docs/protocols/goal-loop.md). Do this in order, and nothing the routine does not allow:

1. Run `scripts/govlog.py run resume`. If it refuses, log its refusal with `scripts/govlog.py add --kind blocker --severity notice --ref "#<N>"`; if the refusal says the efficiency check has tripped, also run `scripts/govlog.py run stop --goal <N> --reason tripped` (the paused run's goal is in `scripts/govlog.py run status`), which logs the urgent escalation. Then end the turn. Never run `run start`: only the maintainer's sitting begins a run.
2. Run `scripts/govlog.py unit verify`, and read every flag before any action. It reconciles each open unit with GitHub and its worktree.
3. Read `scripts/govlog.py review`, then the goal issue, and continue the run by docs/protocols/module-routine.md, checking plan limits first (`scripts/govlog.py run limits`).
