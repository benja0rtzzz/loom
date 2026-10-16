# Adapters charter

Binds the packages under `connectors/adapters/`, and only them. Loom's ADRs
bind these packages too and win any conflict; nothing here binds Loom
(`connectors/CLAUDE.md`).

**Decision.** Loom's core never vendors or ships adapter code. Loom-approved
adapters, the connectors that bring data into a Loom agent, live here as
packages of their own, next to the conformance kit (`kit/`) that proves a tap
honors its contract. Each is its own workspace member: the core package never
depends on one and never ships one. A member is one of two kinds:

- **Tap (out-of-process).** A separate executable speaking the Singer
  stdio+JSON protocol (`DESIGN.md` §3). The core only launches
  `options.command` as a subprocess and reads its stdout (`SingerAdapter`).
  Any language; it never imports Loom.
- **In-app adapter (in-process).** A Python package implementing Loom's
  `Adapter` contract (`src/loom/contracts/adapter.py`), building envelopes
  through Loom's own `NormalizeGate` from the bundle's `normalize`. It names
  `loom` bare (`connectors/CLAUDE.md`) and imports only Loom's public contracts. A host constructs it and
  passes it to `run_cycle`, and the bundle declares it `transport: host`
  (ADR 0012).

Choose a tap wherever a subprocess can run. Choose an in-app adapter only
where one can't: an iPhone app spawns no process (PEP 730).

**Distribution splits per seam, not into one grab-bag.** This directory is
adapters only. Inference providers are a different contract with a different
lifecycle and live in `connectors/providers/`; neither vendors the other.

**Private adapters stay private, on the same contract.** An adapter that
touches private data or infrastructure has no reason to live here. It lives
in a private repo, honors the identical contract, and is provable with the
same `loom-tap-kit` for taps: a dependency, not a fork. The kit holds no
reference back to this directory or to the core (`kit/README.md`).

**The conformance kit is the contract's executable carrier.** `DESIGN.md` §3
states the protocol in prose, and the core's tests encode what the launcher
enforces, but neither is something a tap's own repo can install and run.
`loom-tap-kit` re-derives the same observable checks as an installable
package any tap repo runs against its own executable, without importing Loom.
The kit stays Loom-free. An in-app adapter proves itself against Loom's own
`Adapter` contract instead.

**Why.**
- **The core stays domain-neutral.** The core-vs-bundle discriminator applies
  one level up: adding an adapter never changes Loom's core, and a crashing or
  proprietary adapter never touches the core package.
- **Why two kinds.** Admitting taps only kept process isolation real at the
  package boundary, but it ruled out every host that can't spawn a process.
  The driving case is an iPhone app (Oka) that needs a Gmail adapter on the
  phone. Loom's consumers get approved adapters of either kind here, so the
  second kind joins without weakening the first.

**Verify.**
- Here (paths under `connectors/adapters/`): `kit/` (the checks, in
  `kit/README.md`) and `tap-example/` (the reference tap).
- In the core, which owns both contracts (paths from the repo root):
  `DESIGN.md` §3, `src/loom/adapters/singer.py` and
  `src/loom/contracts/adapter.py`. This charter points at them; it does not
  restate them.
- `tests/test_connectors.py`: the core imports and depends on no member, and
  every member names `loom` bare.
