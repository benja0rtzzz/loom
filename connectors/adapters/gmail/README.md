# loom-adapter-gmail

An in-app Gmail adapter: implements Loom's `Adapter` contract
(`src/loom/contracts/adapter.py` in the core) in-process, for a host
that can't spawn a subprocess (an iPhone app). Declared `transport: host`
(ADR 0012) — the host constructs and runs it directly; Loom's bundle loader
reads no `options` for this transport, so the query string, token callable
and state path are constructor arguments the host supplies, not bundle
config.

See `src/loom_adapter_gmail/adapter.py` for the full contract: what each
constructor argument does, the cursor/identity scheme, and how an HTML body
is reduced to text (standard library only — `html.parser`, no new
dependency).

## When something goes wrong

The host owns Google sign-in and hands the adapter an async token callable.
`fetch()` and `healthcheck()` then fail in one of three ways, and a host can
tell them apart:

| What happened | `fetch()` | `healthcheck()` |
|---|---|---|
| Google refused the key: a 401, or a 403 that says the token's scope is insufficient, from any Gmail endpoint | raises `GmailKeyRefused` | raises `GmailKeyRefused` |
| Anything else over HTTP: another status (including a 403 for quota, a rate limit or an API that is not enabled), or a network failure | raises `httpx.HTTPStatusError` / `httpx.HTTPError`, as before | returns `False`, as before |
| The host's own token callable raised | that exception, unchanged | that exception, unchanged |

`GmailKeyRefused` is what a host catches to show "Reconnect Gmail". Its
`kind` (a `RefusalKind`, also a `str`) says which refusal it was: `unauthorized`
for a 401 (the key is revoked, expired or malformed) or `insufficient_scope`
for a scope 403 (the key lacks a scope the call needs). A 403 counts as a scope
refusal only when Google says so (`errors.py` holds the exact shapes and cites
where each comes from). Any other 403, or a body the adapter can't read, is not
a refused key, since reconnecting can't fix it, and keeps the generic behavior in
the second row. `GmailKeyRefused` is not an `httpx.HTTPError`, so `healthcheck()` can't
swallow it into `False`, which would lose the reason.

```python
from loom_adapter_gmail import GmailKeyRefused

try:
    await adapter.healthcheck()
except GmailKeyRefused as refused:
    show_reconnect_gmail(refused.kind)  # RefusalKind.unauthorized or .insufficient_scope
```

The adapter never rewrites what the token callable raises, since only the host
knows what its own error means.

## Using it from a host

It names `loom` without a URL or commit: the host app pins Loom, libraries
don't (`../CHARTER.md`). Source Loom yourself, since a plain `pip install`
would look for an unrelated `loom` on PyPI.

A uv host that pins `loom` and this package by git, from the same repository
at one commit, resolves cleanly. From a local checkout, this package resolves
`loom` from its own workspace (the root `pyproject.toml` names it
`{ workspace = true }`), so a host that mixes this package by local path with a
Loom from another source fails on conflicting URLs for `loom`; taking Loom
from that same checkout, as editable, resolves. With uv, in the host's
`pyproject.toml`, one of:

```
[tool.uv.sources]
loom = { git = "<Loom's repository URL>", rev = "<commit>" }
loom-adapter-gmail = { git = "<Loom's repository URL>", rev = "<commit>", subdirectory = "connectors/adapters/gmail" }
```

```
[tool.uv.sources]
loom = { path = "<Loom checkout>", editable = true }
loom-adapter-gmail = { path = "<Loom checkout>/connectors/adapters/gmail" }
```

## Tests

`uv run --offline --package loom-adapter-gmail pytest connectors/adapters/gmail/tests`.
Acceptance against a real mailbox is the maintainer's own step.
