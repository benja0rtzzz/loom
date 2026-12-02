# Loom for Claude Code

A Claude Code plugin: `claude --plugin-dir clients/claude-code`. It needs `python3` (3.9 or later) and nothing else.

- **MCP tools** (`loom_*`) translate Loom's Agent API (DESIGN.md §12), one per call. None approves or rejects a proposal.
- **Hooks** send each session start and end, tool use (by name), stop and subagent stop to Loom as one observation.
- **Skills** point at the module routine and at the tools.

The address and the sign-in are the environment's, never a file's: `LOOM_URL` is a running `python -m loom.api`, `LOOM_TOKEN` is a bearer token it issued to this session's caller, and the hooks also need `LOOM_ADAPTER`, the name of a `trigger: push` adapter. Issue the token with `python -m loom.api.tokens issue <bundle.yaml> <caller-id>`, which prints it once; the tools and hooks send it on every call, and a token Loom revoked is refused. Without the address and the token the tools say so and the hooks do nothing.

A record is `id`, `kind`, `session_id`, `at`, and `tool` for a tool use. It never holds a prompt, a tool's input or output, a file or the environment. The adapter that takes it must key on `$.id` and keep the first row, or a resend is stored again:

```yaml
- name: sessions
  trigger: {mode: push}
  normalize:
    mode: passthrough
    type: session_event
    timestamp_from: $.at
    identity: {strategy: natural_key, key: [$.id]}
  ingest: {on_conflict: ignore}
```

A tool use's `id` is Claude Code's own, so running its hook again is a no-op. Any other event is one more of its kind (two Stops, two compactions, two resumes), so its `id` carries the hook's clock; only the same record sent again is a no-op.
