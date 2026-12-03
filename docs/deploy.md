# Installation

From a fresh machine to a Loom agent turning its cycle and serving its API.

## Before you start

Loom never installs anything for you. Install these yourself:

- **Python 3.11+** and **[uv](https://docs.astral.sh/uv/)**.
- **A model** for the bundle you run, named in its `inference.provider`:

  | Provider | What you need |
  |---|---|
  | `anthropic`, `openai`, `openrouter` | An API key |
  | any other name | An OpenAI-compatible server at the bundle's `endpoint` |
  | `mlx` | Apple silicon, and `uv sync --extra mlx` |
  | `claude-cli` | The `claude` CLI, 2.1.229 or later |
  | `codex-cli` | The `codex` CLI, 0.144.1 or later |

Loom checks the provider when a cycle starts (step 3), so a missing one
fails fast with a clear message.

## 1. Install

```sh
git clone https://github.com/benja0rtzzz/loom.git
cd loom
uv sync
```

`uv sync` is the only step that uses the network.

## 2. Pick a bundle

A bundle is one YAML file that declares an agent: its goal, data sources,
measures, capabilities and model. The examples in `tests/bundles/` cover each
shape: `bundle.finance.yaml` is the smallest.

Check that a bundle loads, and see what it declares:

```sh
uv run python -m loom.config tests/bundles/bundle.finance.yaml
```

A bundle with an unknown field or an unsupported option is refused here, with
the reason, before anything runs.

## 3. Turn one cycle

```sh
uv run python -m loom.core path/to/bundle.yaml
```

A cycle reads new data, refreshes the measures and evaluates the goal. It
first checks that the model provider is reachable; if not, it exits with the
reason.

The model is called only when an objective has failed. A new agent with no
data yet reports `no_data` and `reasoned: False`, which is expected.

Data lives in `./.loom/data/<bundle-name>.sqlite3`, relative to where you run
the command. Run every step from the same folder, or set
`storage.options.path` in the bundle.

## 4. Serve the agent API

Issue a token for each caller, then start the server:

```sh
uv run python -m loom.api.tokens issue path/to/bundle.yaml my-app
uv run python -m loom.api path/to/bundle.yaml
```

The server listens on `127.0.0.1` and reads the store the cycle wrote. Try
`GET /health` first; every other route needs the token as a bearer header.
`POST /cycles` turns a cycle on demand. Add `--viewer clients/viewer` for a
live page in the browser.

Read the [security model](instructions/security-model.md) before exposing the
API beyond your own machine.

## 5. Keep it running (macOS)

Loom schedules nothing itself. On macOS, `launchd` turns the cycle on the
bundle's interval and keeps the API up. Two sample plists and their setup are
in [`deploy/launchd/`](../deploy/launchd/README.md): copy them, fill in your
paths and load them yourself.
