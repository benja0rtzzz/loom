# loom-bridge-kit

Conformance kit for OpenAI-compatible inference bridges: sends requests to
a **live endpoint** (`base_url` + `model`, given as parameters — no
subprocess, unlike `loom-tap-kit` in `connectors/adapters/kit`) and checks its responses
against the same observable wire contract the Loom core's
`HttpChatTransport` (`src/loom/inference/http.py`) and structured-output
path (`src/loom/inference/structured.py`) enforce. HTTP only — this
package never imports or vendors Loom code and holds no filesystem
reference to the core or to any bridge: it talks to a bridge only over HTTP,
exactly like `HttpChatTransport` does, so a bridge kept elsewhere depends on
it as it is (`../CHARTER.md`).

## Use it

```python
from loom_bridge_kit import assert_bridge_conforms

def test_my_bridge_conforms():
    assert_bridge_conforms("http://127.0.0.1:8000", "my-model")
```

Or from the shell, no test file needed:

```
uv run --offline --package loom-bridge-kit loom-bridge-kit -- http://127.0.0.1:8000 my-model
uv run --offline --package loom-bridge-kit loom-bridge-kit -- http://127.0.0.1:8000 bridge-example
```

`pytest` stays the real mechanism; the command is a shortcut. This package's
own suite runs the kit against `bridge-example`:
`uv run --offline --package loom-bridge-kit pytest connectors/providers/kit/tests`.

## Dependency footprint

Stdlib only (`urllib.request`, `json`, `dataclasses`) — no `httpx` or
`requests`: a third-party HTTP client would be weight the kit's own users
inherit for nothing (`client.py`).

## Checks implemented (v0)

- **Chat completion shape** — a basic chat request returns a string at
  `choices[0].message.content`, the exact field `HttpChatTransport`
  reads. Anything else (missing field, non-string, non-2xx status,
  unreachable endpoint) fails.
- **Structured-output round trip** — the `prompt_fallback` mechanism the
  core actually uses end to end: a system message instructs the model to
  reply with a JSON object holding exactly `proposals` (a list) and
  `output` (an object); the reply is run through the same tolerant
  extraction `structured.py`'s `_extract_json` uses and checked
  against that generic shape. Bundle-specific `output_schema` validation
  is intentionally out of scope here — that's config, not this seam.
- **Clean error surface on a bad request** — a malformed request (missing
  `messages`) must come back `>=400` with a non-empty, readable body —
  never a 200 with garbage, a hang, or a dropped connection.

## TODO — not implemented, do not assume covered

- **Streaming** (`stream: true` / SSE) — the core doesn't use it today
  (`request_emission` always awaits one full `Completion`), but a real
  bridge fronting a chat UI elsewhere might still need it; no check
  exists yet either way.
- **Tool/function calling** — the core never uses OpenAI-style tool
  calls; action proposals travel through `prompt_fallback` JSON instead
  (DESIGN.md §5). Not a gap in the kit, just explicitly out of scope
  unless the core's mechanism changes.
- **`native`/`grammar` structured-output modes** — `structured.py` itself
  raises `UnsupportedStructuredOutputMode` for anything but
  `prompt_fallback` today; there is nothing to conform to yet on either
  side.
- **Authentication / API-key rejection** — that a bridge requiring auth
  actually rejects a missing/bad key with a clean error, not a silent
  200.
- **`/models` discovery** — no check that a bridge can list what it
  serves.
- **Token-usage field validation** — `usage.{prompt,completion,total}_tokens`
  is read defensively by the core (a non-dict `usage` is just ignored,
  never a failure) so there's little to conform to; a check here would
  mostly be testing the core's tolerance, not the bridge.
- **Concurrent-request / backpressure behavior**.

Each of these is a real gap, not a stylistic choice — implement the one
you need next rather than assuming the kit already covers it.
