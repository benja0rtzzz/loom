# Module routine — the default way of work (permanent carrier)

The maintainer approves a goal's spec, ratifies ADRs, watches its demo and reads one plain
report; tests and mechanical gates sit between, and the maintainer judges direction, never
code (ADR 0015). Coders code in unit worktrees and stage; only the governor runs the doors. A goal has one local branch: each unit is **one commit** on it, and landing folds them into one commit on local main, which the maintainer pushes after the demo. Binding with this file: CLAUDE.md and `judge-protocol.md`.

## Roles

| Class | Who | Holds |
|---|---|---|
| Maintainer | human | per goal: spec approval (a schema change included), the demo and its one plain report; every decision question, restricted lanes, critical questions, ADR ratification |
| Governor | main session (Opus) | the goal issue, spawning, publishing, the goal's one review and its fixes, landing the goal commit on local main |
| Coder | `loom-module-worker` (Haiku) | checklist lines → a staged change and its commit message, in the worktree made for its unit; a fix the review confirmed |
| Reviewer | `loom-judge` (Sonnet, medium effort) | the goal's critical parts, once, at its end; flags only |

## Lanes

One goal file per module (`docs/modules/<lane>.md`) names its goal and scope: an area, not a
limit on workers. A lane owns no worktree: the governor makes one per unit (`git worktree add -b
<lane>/<N>-<slug> .claude/worktrees/<unit> <base>`, the goal branch's tip, or local main for a goal's first unit) and it goes when the unit lands. Paths outside every lane's scope are the
governor's. A wave runs as many workers as the budget breaker allows (`goal-loop.md`), split by
files: units of one goal that must share a file publish in turn, the later restaging onto the goal
branch's tip, and goals open together never share files.

## Goals and units

A goal is about 2 days at 10,000–15,000 source lines. A new goal needs all four: a demo the
maintainer accepts; a named driver (an iOS app that embeds Loom, a tutor app, the dev loop, the Loom app, release); that
size; at most 4 goals open at once, in separate areas.
Its goal issue sits in a milestone unless filed outside on purpose: a theme with as many
goals as it needs (at most 2 milestones open), its description the theme's text, never a
checklist or estimate; `tracker.sh create|edit|close milestone`
keep it. `docs/modules/README.md` indexes them.

- **One goal issue per goal, the only issue kind:** the spec, in the shape under Issues and
  bodies. The maintainer approves it before any worker spawns (a `contracts/` change
  rendered with `scripts/render-schema.py` included) and closes it at demo acceptance.
- **A unit covers some of its goal's checklist lines** (`unit.sh --covers`): the commit header `type(#N)` names the issue and the goal commit says `Refs #N`, never `Closes`. A lane boundary never splits a line: the governor authorizes the
  cross-lane edits in the same commit, as a ruling (Issues and bodies). No line count caps a unit (The unit flow). A goal's units
  cannot touch how we work: gate changes come only from
  a goal opened for them, and `unit.sh` refuses the rest. That goal carries the `gates`
  label, which the governor sets when it files the goal (`tracker.sh create goal … --label gates`)
  and only the maintainer adds later. A goal whose spec changes the schema is filed with it too.
- **Findings and follow-ups are checklist lines on the goal issue**, never issues.
- **Governor docs batch per conversation** into one unit; trivial doc
  fixes ride along with the next related unit.

## Issues and bodies

`scripts/tracker.sh` and the doors refuse a breach, `scripts/tracker-guard.sh` denies the
raw writes, and `tests/test_goal_docs.py` keeps these numbers in step with the scripts' constants.

The delete fence (`scripts/path_guard.py`) is a seatbelt for a subagent's common accidents.
It reads command text (its header names what it cannot see). What enforces is Claude Code's OS sandbox, which the
maintainer turns on in their own settings; no agent changes its own permissions.

- **Issues:** one kind, the goal issue. Title at most 60
  characters, body at most 400 words. A body takes at most 3 edits; an edit that
  only ticks `[ ]` boxes is exempt.
- **The shape of a goal issue:** Why; Rules that must hold; Checklist, each line with its
  proof (the test that fails without it, on real data wherever real data exists); Tricky
  cases to test, for each outside tool the change calls (a CLI, a host, a model) its error, a
  timeout, a revoked credential and malformed output, each with a test; Never; Done (`## Decided`,
  `## Open` and `## Schema` optional: a spec that changes the schema names each entry under
  `## Schema`, since the schema doc's gate test is how we work). `tracker.sh` refuses a body
  missing a section or a checklist line without its proof, and schema entries without the `gates`
  label, at filing or added by an edit.
- **No comments** on an issue: the doors and the guard refuse one. Evidence goes in the goal commit's message or `scripts/govlog.py`.
- **Word caps** live in the scripts: `MAX_MILESTONE_WORDS` (a milestone's description,
  `tracker.py`); `MAX_WRITTEN_WORDS` (a unit's written parts, `unit_door.py`);
  `_MAX_BODY_WORDS` (a commit body, `commit-msg`).  A word is a run of ASCII non-whitespace, counted alike by hook and
  doors; markdown tokens count.
- **Rulings live in issue and log.** A goal-level ruling goes into the goal issue's
  `## Decided`, a governor's own into `scripts/govlog.py`. One edit carries every pending ruling: one given by message waits for the next edit, and the review is spawned after it. A 4th
  body edit is the maintainer's call: raise the cap or split the goal.
- **The goal commit's message is generated** by `land.sh` from the issue: `Refs #N`, what Loom
  now does, `## Decided`, `## Decision` and `## Verified`. There are no PR bodies.
- Read edit counts with `scripts/tracker.sh edits <number>`.

## Questions: critical or decided

A question is **critical** exactly when one of these holds (borderline reads
critical): (1) its answer changes `src/loom/contracts/**` or any schema spelling;
(2) it is a decision the maintainer owns: new access (secrets or credentials),
other repos, machine state, publishing or visibility, history rewrites; (3) it amends or contradicts
decision text (an ADR, DESIGN.md, a charter) or a recorded maintainer ruling; (4) it changes
what a goal is, not how it is built; (5) the governor and the worker still
disagree after one exchange.

A critical question stops that thread while everything
else moves. Any other the governor decides and records as a ruling naming what it
leaves untouched in the schema, the goal line it serves, and what breaks later if
it is wrong. A worker stops and reports a *meaning* the issue leaves open, and
decides a mechanism and says so. A ruling never edits an ADR or a protocol file.

A question to the maintainer is plain words a non-coder answers yes or no, with its trade-off and
a recommendation, and names no path, file, function, flag, constant or command. A question whose
answer changes decision text or this routine carries the new words, so a decision and its wording
are asked once and the same words never again. A step only the maintainer can take (a push, a deletion, an install, a settings or sandbox change) is one ready command in its own block.

## Sittings and runs

A **sitting** is the maintainer and the governor reviewing state (usage and
session limits included) and setting direction. A **run** is the governor
orchestrating alone: anything unusual goes to `scripts/govlog.py`, not into chat, and the
maintainer reviews it at the next sitting; a critical stop goes up at once, logged
with `--severity urgent`. A line parked on the maintainer does not stop a run.

Every session logs under its own `--project`. An entry is a plain sentence, 400 characters at most (a note, 300) and a note needs `--ref`. A ruling
attributed to the maintainer carries their words (`--by maintainer --quote`). `strike` marks an
entry (the goal end's prune deletes it, after saving it in the report), and only the maintainer strikes their ruling. Only the maintainer marks an
urgent entry reviewed (`review --mark --by maintainer`), and `review` counts the unreviewed entries
the governor struck. `review --for maintainer` is the sitting's brief, and `govlog.py report --goal N` is the goal's report.
`goal-loop.md` holds the rest of the log: the record and the notes, how an entry is closed, the session start and the goal end's prune.

The same file holds each worker's resume checkpoint, the `units` table: a worker
runs `govlog.py unit set <unit> ...` after every step, and `unit close`
ends a row, `unit drop` one never published. A row is disposable: the work
lives on the branch and worktree.

## The unit flow

1. **Goal ready.** The governor files the goal issue (`tracker.sh create goal`);
   the maintainer approves it before anything spawns. The issue body IS the brief: a coder
   gets the issue number and its checklist lines. A meaning left open means it is not ready.
2. **Coder** (Haiku), in its unit worktree on `<lane>/<N>-<slug>`, branched from the goal branch's
   tip: one well-scoped change (a unit too large is split), code and tests together; the test files
   that cover it green (`uv run --offline pytest -q <files>`): the files it edits under `tests/` plus
   the tests of each source or script file it edits, or the product group when it has none of those;
   never the full suite, which the landing runs once (step 4); the pre-publish checks; stage; the
   commit message in a file outside the tree. Report and stop: a coder writes no GitHub. The governor
   publishes with `scripts/unit.sh <N> --covers "<checklist line>" --suite "<result>" --mutation
   "<what you broke, and the test that failed>" --msg-file <f>`. That commits the change as the unit's
   one commit on the tip of the goal's local branch (`goal/<N>-<slug>`, the title in kebab case, made
   from main by the first unit; a conflict refuses and the unit bounces), ticks the covered lines (a
   box-only edit, exempt from the edit cap) and prints `critical: none` or `critical: <reasons>`, then
   a line per decision question. Nothing reaches origin. The governor records the unit (`govlog.py
   unit set <unit> --status published --head-sha <sha>`) and closes it once its test and mutation
   check out. The door refuses a header the diff contradicts (`kinds.toml` decides) and a unit that
   touches how we work, unless the goal carries the `gates` label. Each pre-publish check is a
   recurring bounce:
   - a change a person sees (the viewer, any page) is opened in a real browser
     with realistic data: nothing in the Scope missing, nothing overflowing;
   - rows another process reads together are written in one transaction;
   - no state outlives the call that set it: values pass explicitly, never as
     instance or module state reused across cycles.

   A command a guard refuses, or a gate that blocks the change, is a stop-and-report,
   never a substitution.
3. **Review, once, at the goal's end.** When every checklist line is ticked and every unit is
   closed, the governor picks the critical parts: what `scripts/danger.py outcome --base main --head
   <the goal branch>` flags, and the files the scope makes likeliest to need fixing. A **review
   trigger** is one of:
   - the schema: a path of `src/loom/contracts/`, checked against the entries the spec approved;
   - referee code: how we work except its prose and its caps (scripts, hooks, `.claude/`,
     `kinds.toml`, gate tests and their helpers, the files that decide what the suite runs), or a
     gate taken out of a class or a deny rule removed;
   - a dependency: a manifest or the lockfile;
   - an outside host: a line added to executable code naming a host the base tree lacks;
   - a destructive store change: an added `DROP`, `DELETE FROM`, `TRUNCATE` or column-dropping
     `ALTER` under `src/loom/storage/` or in a migration;
   - a sensitive path, or harm over its line;
   - an existing test case changed or removed (one moved with its name and body to another file is
     no change; a new case never fires it), a module-level skip added, or an ADR citation taken
     out of code.

   One `loom-judge` (Sonnet, medium effort) reads those parts blind (`judge-protocol.md`), flags,
   and edits and posts nothing. Each finding the governor confirms goes to a fresh coder (Haiku) as
   well-scoped units, published like any other; nothing is reviewed twice: the governor checks each
   fix's named test and mutation. The governor fixes itself only when a fix is about 15 lines or fewer,
   makes no design choice and touches no path of a class in `scripts/danger.py`, and `scripts/govlog.py`
   records it.
4. **Landing** is decided by code alone, from what the goal's units touch.
   - **Ask:** a decision question is one plain sentence a non-coder can answer yes or no, like
     "raises the tooling budget from 170 s to 200 s". Code asks one for: decision text, the words of
     `DESIGN.md`, `docs/decisions/`, `connectors/CLAUDE.md` or the charters
     `connectors/adapters/CHARTER.md` and `connectors/providers/CHARTER.md`; how we work, in prose; a cap or budget
     raised, named with old and new; new access (credentials, scopes, signing), said as what Loom
     can now reach. The landing prints each and the goal commit's `## Decision` carries them; the
     maintainer answers them at the demo, before pushing.
   - **Land:** `scripts/land.sh <N> --outcome "<line>"` refuses while a line is unticked, the main
     checkout is unclean or off main, or main has moved past the goal's fork. It folds the goal branch
     into one commit (`goal(#N): <title>`, `Refs #N`, what Loom now does, `## Decided`, `## Decision`,
     `## Verified`) and runs on it the product tests (those not marked `tooling`), and of the tooling
     tests the files `scripts/tooling_map.py` maps to what changed (`tests/test_tooling_map.py` keeps
     the map complete), plus each connector member the goal touches: the suite's one run per goal; goal
     end runs the tooling group once more. The suite lock stays shared on purpose, so that CPU measure is
     honest: a coder or reviewer never points `LOOM_SUITE_LOCK` elsewhere. Green, it moves local main to
     that commit, prints any group over its CPU share, and pushes nothing.
   - **Demo, then push:** the demo runs on local main. Accepted, the maintainer pushes; if not, a fix is
     a unit like any other and `land.sh <N>` again replaces the unpushed commit. Once origin holds
     it, a follow-up is a new goal. Once pushed, `land.sh <N> --finish` removes the goal's branch and
     leftover units and refuses until the push is seen.

## Authority and harm

**Authority** is a diff that changes a decision: a decision question. A change decides by the class it
touches: `scripts/danger.py` `CLASSES`
is the one table, and `test_every_gate_test_is_classed` guards its gate test files. A path
decides because reading a file for what changed cannot be complete; content is read only where a
miss is cheap, and that is the words of decision text.

**Harm** is an estimate, from the rule in `scripts/danger-fit.json`: how likely a later fix is to
trace back to the change, a review trigger when over its line (ADR 0015 has the evidence). The
frozen fit is the only number: a guess is an input no code can check, so landing reads only what
code computes. `scripts/danger_calibrate.py` `--check` verifies it at each goal's end
(`goal-loop.md`); a landing never blocks on the fit's age.

## Reports and the outcome line

The maintainer gets one plain report per goal, no per-unit ping: how to watch the demo, then each
decision question as its one sentence (or a recorded Question, Context as plain facts,
Options with cost, Recommendation), what the reviews found, then what the loop learned.
A critical stop, or every running unit blocked on a question, goes out at once.

Every goal ends with one structured line `land.sh` writes into the goal commit's message, so outcomes are queried, not reconstructed from prose:

```
Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95
```

`findings` is the review's missing-proof items the governor confirmed; `mutation` is the
governor's breaks-when-broken result (`killed`, `survived`, or `none` when not run);
`fixes` is the earlier goal this one repairs, or `-`; `minutes` runs from the first worker spawn to
landing. The landing adds ` tooling=<s> product=<s>` to the line it writes: each group's CPU
from the suite's own `suite:` line, `-` for a group that did not run. The product figure and a
whole tooling run's are kept beside the governor log for the next landing's delta; a mapped subset's only shows in the line.

## Autopilot and stop rule

While nothing goes off course the governor keeps spawning workers on the open
lines of approved goal issues without asking. Off course means main red, the
efficiency check tripping or a worker's critical stop. Context is the breaker's
(`goal-loop.md`).

## Loom and its apps

Loom is high-contact: everything above applies. Apps (the first two drivers) are
low-ceremony, built by the dev-loop bundle: an app is
done when its checklist passes and the maintainer says it behaves as they want,
and it can be reopened.
