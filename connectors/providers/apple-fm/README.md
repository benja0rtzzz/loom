# loom-apple-fm

In-app `ChatTransport` over Apple Foundation Models, for a host that can't
run a local server (an iPhone app -- see `../CHARTER.md` for why this is a
provider, not a bridge). Names `loom` without a commit (the host app pins
Loom; "For hosts" below says how to source it) and imports only its public
contracts (`src/loom/inference/{transport,schema}.py`, `src/loom/contracts/bundle.py`).

## For hosts: source Loom yourself

A plain `pip install` would look for an unrelated `loom` on PyPI, so the host
sources Loom itself, as `../../adapters/gmail/README.md` ("Using it from a host")
shows; this package's entry is `subdirectory = "connectors/providers/apple-fm"` from git,
or `{ path = "<Loom checkout>/connectors/providers/apple-fm" }` beside an editable `loom`.

Tests: `uv run --offline --package loom-apple-fm pytest
connectors/providers/apple-fm/tests`.

## Shape

Apple's own C layer -- `apple/python-apple-fm-sdk`'s `foundation-models-c`
SwiftPM package (`native/build.sh`'s pin) -- over a hand-written Swift shim:
`src/loom_apple_fm/_bindings.py` calls it through `ctypes`
(stdlib, available on iOS); `transport.py` is the `ChatTransport`.

## Device-only constraint

Apple Foundation Models / Apple Intelligence is exercised **only on a
paired iPhone**, never the Mac or the Simulator (maintainer ruling
2026-10-02) -- that includes this package's own test suite. Mac-side tests
cover what needs no model: `_schema.py`'s JSON-Schema mapping (including
against the real native schema builder -- pure data-structure construction,
never `SystemLanguageModel`/`LanguageModelSession`), `transport.py`'s
status-code -> error mapping, and the `ctypes` signature contract in
`_bindings.py` against `native/build.sh macos`'s built library symbols
(`dlopen`+`dlsym` only, nothing called).

## Structured output

`AppleFoundationModelsTransport(bundle=bundle)` builds the bundle's emission
schema natively once, at setup; if that fails or `_schema.py` can't map it,
every request uses `prompt_fallback` (so does a later native `invalid_schema`);
`fallback_reason` (also logged) says why.

## Bounded wait

Each native request (the answer, and each token count behind `usage`) waits
at most `timeout` seconds (a constructor option, default 120; on-device
answers take 7-8 s). Past it the task is cancelled once and
`RequestTimeoutError` (a `TransportError` naming `timeout` and the limit) is
raised, so a host's cycle ends loudly instead of hanging; a count that times
out only makes `usage` `None`.

## Build the native library

```
native/build.sh macos   # for tests/test_bindings_contract.py
native/build.sh ios     # for a host app's device + Simulator build
```

Both clone+pin `apple/python-apple-fm-sdk` into a gitignored cache (needs
network the first time). `macos` prints a `.framework` path; `ios` builds
both a device slice (`iphoneos` arm64) and a Simulator slice
(`iphonesimulator` arm64 + x86_64) and prints the path to the combined
`FoundationModelsC.xcframework`. Building for the Simulator is allowed;
running the model there is not.

Every build is restamped from Apple's own product name to
`FoundationModelsC` (`native/build.sh` says why).

## Host lookup

A host app embeds and signs `FoundationModelsC.xcframework`'s resolved
framework in its own `Frameworks/` directory. `FoundationModelsLibrary.load()`
(`src/loom_apple_fm/_bindings.py`) finds it there by default: it walks up
from its own file to the first `*.app` ancestor -- the main bundle --
which works under embedded CPython on iOS because this package's files ship
inside `<App>.app` alongside it. Set `LOOM_APPLE_FM_LIBRARY_PATH` to override
(tests use this to dlopen the macOS build; a host embedding the framework
somewhere else can use it too).
