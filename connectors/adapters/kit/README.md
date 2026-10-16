# loom-tap-kit

Conformance kit for Singer-protocol taps: launches a tap **executable** as a
subprocess and checks its stdout against the same observable contract
Loom's launcher (`src/loom/adapters/singer.py`, in the core) enforces.
Stdio only — this package never imports or vendors Loom code and holds no
filesystem reference to the core or to any tap: it talks to a tap only over
stdio, exactly like the launcher does, so a tap in a private repo depends on
it as it is (`../CHARTER.md`). It has no runtime dependency at all.

## Use it

```python
from loom_tap_kit import assert_tap_conforms

def test_my_tap_conforms():
    assert_tap_conforms(["my-tap"])
```

Or from the shell, no test file needed:

```
uv run --offline --package loom-tap-kit loom-tap-kit -- my-tap
uv run --offline --package loom-tap-kit loom-tap-kit -- tap-example
```

`pytest` stays the real mechanism; the command is a shortcut. This package's
own suite runs the kit against `tap-example`:
`uv run --offline --package loom-tap-kit pytest connectors/adapters/kit/tests`.

## Checks implemented (v0)

- **Valid line-delimited JSON** — every non-blank stdout line parses as
  JSON. An invalid line is a broken tap, not a tolerable one (the launcher
  raises on it).
- **SCHEMA precedes RECORD** — for every stream, a SCHEMA message appears
  before that stream's first RECORD.
- **RECORD payload shape** — every RECORD's `record` field is a JSON
  object.
- **STATE payload shape** — every STATE's `value` field is a JSON object.
- **STATE emission** — at least one STATE message by the end of the run
  (`require_state=False` opts a legitimately stateless tap out).
- **Clean exit** — the subprocess exits 0 on an ordinary run.

## TODO — not implemented, do not assume covered

- **STATE resumption correctness** — that a second run given the prior
  STATE actually skips already-emitted records (kit only checks *shape*,
  not resume behavior, except in this package's own `tap-example` regression
  test, which is tap-specific, not a general kit check yet).
- **Discovery/catalog mode** (`--discover`) validation.
- **RECORD payloads validated against their stream's declared SCHEMA**
  (structural, not just "is an object").
- **`key_properties` validation** on SCHEMA messages.
- **Non-zero-exit partial-output tolerance** — that a tap which fails
  mid-stream still emits usable RECORD/STATE before dying (Loom's launcher
  tolerates this; the kit doesn't yet assert a tap *produces* partial output
  under injected failure).
- **Auth/config error handling** — malformed config exits non-zero with a
  useful stderr message.
- **Streaming/backpressure behavior** (a tap that flushes incrementally
  rather than buffering everything before exit).

Each of these is a real gap, not a stylistic choice — implement the one you
need next rather than assuming the kit already covers it.
