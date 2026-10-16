# Sample launchd agents

Two sample `launchd` property lists for running a Loom deployment on macOS:

- `com.loom.api.plist` — the read surface, `python -m loom.api <bundle.yaml>`
  (DESIGN.md §12). Long-running; `KeepAlive` restarts it on a crash
  (`SuccessfulExit=false`, so a clean exit is never auto-restarted), throttled
  by `ThrottleInterval` so a crash loop can't spin the host.
- `com.loom.core.plist` — the on-demand heartbeat, `python -m loom.core
  <bundle.yaml>` (one turn per invocation — CLAUDE.md's Commands section).
  `StartInterval` makes launchd the scheduler; Loom itself never schedules
  (DESIGN.md §5) — `loom.core` only ever runs one cycle and exits.

**These are samples, not an installer.** Nothing in this repo writes to
`~/Library/LaunchAgents`, calls `launchctl`, or otherwise registers a
service — process aliveness belongs to the OS, and installing a launchd job
is a decision only the machine's owner makes. You copy, edit, and load these
by hand.

## Placeholders

Every `__NAME__` token must be replaced before a sample will run — launchd
does not expand `~`, shell variables, or a login shell's `PATH`, so every
path in these files must already be absolute.

| Placeholder        | What it is                                            | Example                          |
|---------------------|--------------------------------------------------------|-----------------------------------|
| `__UV_BIN__`         | Absolute path to the `uv` binary (`which uv`)          | `/opt/homebrew/bin/uv`            |
| `__UV_BIN_DIR__`     | The directory containing `__UV_BIN__` (for `PATH`)     | `/opt/homebrew/bin`               |
| `__LOOM_REPO__`      | Absolute path to this repo checkout                    | `/Users/you/Documents/loom`       |
| `__BUNDLE_YAML__`    | Absolute path to the bundle you're deploying           | `/Users/you/Documents/loom/tests/bundles/bundle.fleet.yaml` |
| `__HOME__`           | Your absolute home directory (for the log paths)       | `/Users/you`                      |

A one-liner per file, run from the repo root once the values above are known:

```sh
sed -i '' \
  -e "s#__UV_BIN__#$(which uv)#g" \
  -e "s#__UV_BIN_DIR__#$(dirname "$(which uv)")#g" \
  -e "s#__LOOM_REPO__#$(pwd)#g" \
  -e "s#__BUNDLE_YAML__#/absolute/path/to/your-bundle.yaml#g" \
  -e "s#__HOME__#$HOME#g" \
  deploy/launchd/com.loom.api.plist deploy/launchd/com.loom.core.plist
```

## Rendering the heartbeat plist from a bundle

The core sample's `StartInterval` (300s) is only a placeholder cadence. The
bundle owns it: `goal.evaluate_every` is the cadence hint for this external
scheduler. Render a plist with `StartInterval` derived from it (and
`__BUNDLE_YAML__` filled with the bundle's absolute path):

```sh
uv run --offline python -m loom.config --launchd /absolute/path/to/your-bundle.yaml \
  > /tmp/com.loom.core.plist
```

One job runs the whole cycle, so each adapter polls once per `evaluate_every`;
a `trigger.interval` other than that is refused at load. The
machine-derived placeholders (`__UV_BIN__`, `__LOOM_REPO__`, `__HOME__`, …)
are still yours to fill with the `sed` line above (pointed at
`/tmp/com.loom.core.plist`), then install that file in place of the sample.

## Install (manual — Loom never does this for you)

```sh
mkdir -p ~/Library/Logs/loom
cp deploy/launchd/com.loom.api.plist deploy/launchd/com.loom.core.plist ~/Library/LaunchAgents/
plutil -lint ~/Library/LaunchAgents/com.loom.api.plist ~/Library/LaunchAgents/com.loom.core.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.loom.api.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.loom.core.plist
```

`launchd` requires the log directory (`~/Library/Logs/loom/`) to already
exist — it will not create it. To stop and remove:

```sh
launchctl bootout gui/$(id -u)/com.loom.api
launchctl bootout gui/$(id -u)/com.loom.core
rm ~/Library/LaunchAgents/com.loom.api.plist ~/Library/LaunchAgents/com.loom.core.plist
```

## Naming and defaults

- **Label** — reverse-DNS-shaped (`com.loom.api`, `com.loom.core`), the
  ordinary launchd convention; adjust the leading component if you don't
  want the two Loom jobs colliding with another `com.loom.*` label on the
  same machine.
- **`ThrottleInterval` (API, 30s)** — long enough that a persistent failure
  (e.g. a missing/mismatched inference provider — see the startup probe)
  doesn't spin-loop the host, short enough that a transient crash recovers
  quickly.

Both are examples, not requirements — edit them for your deployment.
