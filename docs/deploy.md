# Cold-start deploy

Walking a fresh machine from `git clone` to a Loom agent turning its
heartbeat and serving its read surface. This is the *sequence* and its
verification steps only — command flags live in `CLAUDE.md`'s Commands
section, plist mechanics live in `deploy/launchd/README.md`; neither is
restated here.

**What this is not.** Not an installer: Loom is a tenant, not an admin
(`CLAUDE.md`). Every step below either runs a command already documented
elsewhere, or is explicitly the human's own manual action.

## Prerequisites — the human's job, not Loom's

Ratified decision text (maintainer 2026-07-26): **declare + probe,
never install**. Loom's own code never shells out to an installer or package
manager for its own dependencies — you install these yourself, however you
normally would on your machine:

- **`uv`** — this repo's package/venv manager. `which uv` to confirm it's on
  `PATH`.
- **`codex-cli`**, if the bundle you're deploying uses
  `inference.provider: codex-cli` (the subprocess transport,
  `src/loom/inference/codex.py`) — or whatever else your bundle's
  `inference.provider` needs (a local HTTP server, a cloud API key in the
  environment, etc.). Loom does not check any of this until step 4 below,
  and it never checks it by asking you to run a command up front — the
  *probe* is the check (see step 4).

## 1. Clone and install dependencies

```sh
git clone https://github.com/benja0rtzzz/loom.git
cd loom
uv sync
```

`uv sync` installs the locked dependency set (`pyproject.toml` / `uv.lock`),
the only use of the network. Every command after this point uses
`uv run --offline` (`CLAUDE.md`, Commands).

## 2. Wire the git hooks (once per clone)

```sh
bash scripts/setup-hooks.sh
```

Points `core.hooksPath` at `.githooks/` so the `pre-commit` (`kinds.toml`) and
`commit-msg` gates run for every commit from this checkout; git never tracks
`.git/config`, so a fresh clone starts without it.

## 3. Have a bundle ready

A deployment is one bundle YAML (`src/loom/contracts/bundle.py` is the
authoritative field set; `tests/bundles/*.yaml` are worked examples of the
shape). Point every subsequent command at its absolute path. Two things
worth knowing before step 4:

- Which adapter transports and triggers `python -m loom.core` can construct is
  `src/loom/core/__main__.py`'s; a bundle declaring one it cannot is refused
  at load, so it never reaches the cycle.
- `tests/bundles/bundle.reference.yaml` shows the bundle shape and a real
  `codex-cli` provider, but is not turnable as-is (its header comment says why).

## 4. Turn one heartbeat cycle — this is also your provider check

```sh
uv run --offline python -m loom.core <bundle.yaml>
```

This single command *is* the "is my inference provider installed and
working" check — there is no separate manual verification step, by design
(prerequisites, above). Order of operations
(`src/loom/core/__main__.py::_run`, exercised end-to-end by
`tests/test_core_main.py`):

1. The bundle's capability registry is built.
2. If `inference` is configured, the transport is constructed and
   **`probe()`**'d before anything else touches it. For `codex-cli` this
   runs `codex --version` (read-only subprocess) and checks it against
   `MIN_CODEX_VERSION` in `src/loom/inference/codex.py` — **0.144.1**, the
   version this repo's transport is verified against. On failure the command
   exits **1** with the probe's own message (there are three, in the same
   file) — quote it, don't re-diagnose.
3. The cycle reasons, and spends an inference call, only when an objective
   is `failed` (not `no_data`): `off_target` in
   `src/loom/core/loop.py::run_cycle`. A brand-new deployment with no
   observations yet evaluates its objectives `no_data`, so the *first* cold
   cycle typically probes your provider without spending a real inference
   call. That is a property of your bundle's objectives, not a Loom
   guarantee: an objective already failed on cycle one reasons for real
   immediately.

Expect one line per objective plus a `reasoned: True/False` line
(`_report` in `__main__.py`) — `reasoned: False` on a quiet cycle confirms
step 3's default without you needing to read logs.

## 5. Serve the read surface

```sh
uv run --offline python -m loom.api <bundle.yaml> [--host H] [--port P]
```

Reads the same SQLite file step 4 writes (`SqliteStorageBackend`'s default
`./.loom/data/<bundle-name>.sqlite3`, resolved from the current working
directory — run steps 4 and 5 from the same directory, or set
`storage.options.path` in the bundle). It serves the agent API
(DESIGN.md §12, `src/loom/api/app.py`), reading stored state and never
recomputing a cycle; `/health`, `/info` and `/status` are the first reads to
try, and `tests/test_api.py` holds their shapes.

## 6. Optional (macOS): install as launchd services

Two sample `launchd` plists ship at `deploy/launchd/`
(`com.loom.api.plist`, `com.loom.core.plist`) — **samples you copy, edit,
and load by hand**; nothing in this repo writes to
`~/Library/LaunchAgents` or calls `launchctl` for you. Placeholders, the
`sed` one-liner, rendering the heartbeat plist from your bundle's
`goal.evaluate_every`, and the install/uninstall commands are all in
`deploy/launchd/README.md` — follow it directly rather than here.
