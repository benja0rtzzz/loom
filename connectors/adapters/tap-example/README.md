# tap-example

The reference Singer-protocol tap. One fixed stream (`widgets`), three
records, a `--state` bookmark — the minimum shape that passes
`loom-tap-kit`'s conformance checks.

A tap never imports Loom (`../CHARTER.md`).

## Scaffold a new tap from this one

```
cp -r connectors/adapters/tap-example connectors/adapters/tap-<yours>
```

Then, in the copy:

1. Rename the package (`tap_example` → `tap_<yours>`) and update
   `pyproject.toml`'s `name` / `[project.scripts]` entry point.
2. Replace `STREAM`, `SCHEMA`, and the record source in `src/tap_<yours>/tap.py`
   with your real data.
3. Name it in the root `pyproject.toml`'s `[tool.uv.sources]` as
   `{ workspace = true }`; the workspace's member glob already finds it.
4. Run the kit until green: a one-line test importing
   `loom_tap_kit.assert_tap_conforms`, or
   `uv run --offline --package loom-tap-kit loom-tap-kit -- tap-<yours>`
   (`../kit/README.md`).

The kit's README lists exactly which checks it implements: green on those is
necessary, not sufficient, so read its TODO list before assuming full
coverage. The protocol itself, and what "conforms" means, are the kit's and,
one level up, the core's (`DESIGN.md` §3).

## Run it directly

```
uv run --offline --package tap-example tap-example
uv run --offline --package tap-example tap-example --state path/to/state.json
```
