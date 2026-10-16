# Providers charter

Binds the packages under `connectors/providers/`, and only them. Loom's ADRs
bind these packages too and win any conflict; nothing here binds Loom
(`connectors/CLAUDE.md`).

**Decision.** Loom's core harness targets one lingua franca at the inference
seam: an OpenAI-compatible HTTP interface (`DESIGN.md` §5). That means a base
URL plus a model, a `POST <endpoint>/chat/completions` request and, for
structured output, the `prompt_fallback` mechanism (`src/loom/inference/structured.py`).

This directory does not own that contract. It is the home of Loom-approved
inference providers, each its own workspace member that the core package
never depends on or ships, in two kinds:

- **Bridge (out-of-process).** Anything that makes a model reachable at that
  HTTP surface when it isn't natively. It is a server; the kit talks to it
  only over HTTP.
- **In-app provider (in-process).** A Python package implementing Loom's
  `ChatTransport` (`src/loom/inference/transport.py`) directly and carrying
  `locality` (`HostTransport`). It names `loom` bare (`connectors/CLAUDE.md`)
  and imports only Loom's public contracts. A host passes it to `run_cycle`, and the bundle declares
  `inference.provider: host` (ADR 0012).

Neither kind is a model, a prompt template or a retry policy; those stay the
core's job. Choose a bridge wherever a local server can run. Choose an in-app
provider only where one can't: an iPhone app runs no server.

**Cloud OpenAI-compatible providers need nothing here.** OpenRouter, OpenAI,
and anything else already speaking this HTTP contract are configured directly
in a bundle's `InferenceConfig` (`provider`, `endpoint`, `model`). Building a
member for one would be pure duplication. This directory exists for runtimes
that are real and useful but have no HTTP face of their own. The most
concrete is Apple Foundation Models: on a Mac it could be a bridge; on an
iPhone it must be an in-app provider.

**Distribution splits per seam, not into one grab-bag.**
`connectors/adapters/CHARTER.md` argues the general case: why a seam lives
outside the core package at all, and why per seam. This charter applies it
without restating it. This directory is inference, `connectors/adapters/` is
adapters; neither vendors the other.

**Why two kinds.** Admitting HTTP bridges only kept the kit and every member
free of Loom, but it ruled out every host that can't run a local server. The
driving case is an iPhone app (Oka) reasoning with Foundation Models on the
phone. Loom's consumers get approved providers of either kind here. The kit
stays Loom-free and checks bridges. An in-app provider proves itself against
Loom's own `ChatTransport` contract, on the device it targets.

**Verify.**
- Here (paths under `connectors/providers/`): `kit/` (the checks, in
  `kit/README.md`) and `bridge-example/` (the reference
  bridge).
- In the core, which owns the contract (paths from the repo root):
  `DESIGN.md` §5, `src/loom/inference/http.py`,
  `src/loom/inference/structured.py` and `src/loom/inference/transport.py`.
  This charter points at them; it does not restate them.
- `tests/test_connectors.py`: the core imports and depends on no member, and
  every member names `loom` bare.
