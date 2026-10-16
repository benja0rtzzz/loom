# bridge-example

The reference inference bridge. One route (`POST /chat/completions`),
canned/deterministic responses, stdlib-only — the minimum shape that
passes `loom-bridge-kit`'s conformance checks.

## When you need a bridge, and when you don't

Any provider that already speaks OpenAI-compatible HTTP needs **no bridge**:
point a bundle's `InferenceConfig` at it (`../CHARTER.md`). A bridge is for a
model runtime with no HTTP face at all. Its whole job is narrow: accept the
request shape `HttpChatTransport` sends (`model` + `messages`,
`POST <endpoint>/chat/completions`) and return the reply shape it reads
(`choices[0].message.content`). A bridge never imports Loom.

## Scaffold a new bridge from this one

```
cp -r connectors/providers/bridge-example connectors/providers/bridge-<yours>
```

Then, in the copy:

1. Rename the package (`bridge_example` → `bridge_<yours>`) and update
   `pyproject.toml`'s `name` / `[project.scripts]` entry point.
2. Replace `_completion_text` in `src/bridge_<yours>/server.py` with a
   real call into whatever model runtime you're bridging (e.g. Apple
   Foundation Models).
3. Name it in the root `pyproject.toml`'s `[tool.uv.sources]` as
   `{ workspace = true }`; the workspace's member glob already finds it.
4. Run the kit against it while it's running:
   ```
   uv run --offline --package bridge-<yours> bridge-<yours> --port 8000 &
   uv run --offline --package loom-bridge-kit loom-bridge-kit -- http://127.0.0.1:8000 <model-name>
   ```

The kit's README (`../kit/README.md`) lists exactly which checks it
implements: green on those is necessary, not sufficient, so read its TODO
list before assuming full coverage. The wire contract itself is the kit's
and, one level up, the core's (`DESIGN.md` §5).

## Run it directly

```
uv run --offline --package bridge-example bridge-example --port 8000
```
