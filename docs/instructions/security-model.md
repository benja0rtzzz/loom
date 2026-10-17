# Security model

The human gate is an execution guarantee, not access control. Know which one
you have before you serve the API.

**What the gate guarantees.**

- The model cannot approve. Its output is only ever a proposal; a capability
  whose gate resolves to `approval: human` is parked, and nothing in the
  cycle releases it; only `POST /proposals/{id}/approve` does.
- Approval releases exactly what was parked. The request body carries only
  the approving `actor`; the method and params come from the proposal the
  ledger recorded. Approval re-runs validation and the gate before executing,
  so a condition that now denies still stops it. A second approve, or an
  approve after a reject, is refused (`409`).
- Every release (approve or reject) is written to the audit ledger with
  the actor it named.
- The model never chooses where a handler writes. A capability that declares
  `workspace: true` gets a folder Loom made, and neither the declaration nor the
  app supplies a path (ADR 0008 §1; DESIGN.md §6 has the pointers).
- A wrong param is retried, never executed: it goes back to the model with the
  errors (DESIGN.md §6), and the gate re-runs the same check before anything
  executes.

**What it does not guarantee.**

- The agent API has no authentication. Anything that can send an HTTP request
  to its port can list proposals, read status, approve or reject, start a cycle
  (`POST /cycles`) or add observations (`POST /observations`); `curl` is enough.
  A cycle spends model calls, and an added record extraction calls,
  within the bundle's `limits`; the gate still governs what a cycle may do.
- The approving actor is client-asserted. The body's `actor` (e.g.
  `{"id": "me", "kind": "human", "authenticated": true}`) is accepted as
  sent: nothing checks that a human made the call, the ledger records
  whatever the caller claimed, and a capability `condition` on `actor.*` is
  re-evaluated at approval against that same claim.
- So the gate is no boundary between processes on your machine: any local
  process (including a handler you bind that can make HTTP requests) can
  release a parked `dangerous` proposal while the API is running.
- The workspace is where Loom tells a handler to write, not a sandbox. A
  handler is code you bind: it can open any path its process can, Loom's own
  store included. The import-boundary test
  ([ADR 0008](../decisions/0008-security-posture.md)) scans only Loom's packaged
  handlers, and only their imports.

**Operate accordingly.**

- `python -m loom.api` binds `127.0.0.1` by default. Keep it on loopback:
  `--host` overrides it, and binding a non-loopback address (e.g. `0.0.0.0`)
  hands approval to every host that can reach the port, over plain HTTP.
- Requests are refused (`400`) unless their `Host` header is loopback, the
  bound `--host`, or a name passed with `--allow-host` (repeatable); a guard
  against DNS rebinding, not authentication. A wildcard bind admits no LAN
  address by itself: serve LAN clients with, e.g.,
  `--host 0.0.0.0 --allow-host 192.168.1.20`. IPv6 hosts are refused.
- Serve the API only on a machine whose local processes you trust, and only
  while you need it.
- Loom's security posture (least privilege, tenancy, secrets as vault refs)
  lives in [ADR 0008](../decisions/0008-security-posture.md); it does not cover
  access to the API.
