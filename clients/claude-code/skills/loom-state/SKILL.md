---
name: loom-state
description: Read the dev loop's state through Loom's MCP tools. Use to see a goal's status, recent cycles, observations, or the proposals waiting on a human.
---
The `loom_*` tools translate Loom's Agent API (DESIGN.md §12) for the Loom that `LOOM_URL` names, signed in with `LOOM_TOKEN`.

- `loom_status`, then `loom_cycles` and `loom_cycle` for what each cycle saw and proposed; `loom_info`, `loom_definition` and `loom_reports` for what the agent is and measures.
- `loom_observations` reads the log: choose `select` fields and a CEL `filter`. This plugin's hooks put session events on the push adapter `LOOM_ADAPTER` names (its shape: `clients/claude-code/README.md`).
- `loom_proposals` lists what the gate parked for a human. No tool here approves or rejects one: say what waits, then stop.
- `loom_run_cycle` starts a cycle (a resent key returns the first result); `loom_add_observations` hands records to a push adapter.
- A refusal comes back with Loom's status and reason. Read it before trying again.
