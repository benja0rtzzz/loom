# Module routine — the default way of work (permanent carrier)

The maintainer approves a goal's spec, ratifies ADRs, watches its demo and reads one plain
report; tests and mechanical gates sit between, and the maintainer judges direction, never
code (ADR 0015). Workers code in unit worktrees and stage; only the governor writes GitHub. A
goal has one branch and one PR: each unit is **one commit** on the goal branch covering
checklist lines of its goal issue, and the PR, opened when every line is ticked, is
rebase-merged at demo acceptance. Binding with this file: CLAUDE.md and `judge-protocol.md`.

## Roles

| Class | Who | Holds |
|---|---|---|
| Maintainer | human | per goal: spec approval (a schema change included), the demo and its one plain report; every decision question, restricted lanes, critical questions, ADR ratification |
| Governor | main session (Opus) | the goal issue, spawning, publishing, verification, triggered reviews, opening the goal PR and landing it at demo acceptance |
| Module worker | `loom-module-worker` (Sonnet 5.5; Haiku for mechanical units) | checklist lines → a staged change and its commit message, in the worktree made for its unit |

## Lanes

One goal file per module (`docs/modules/<lane>.md`) names its goal and scope. A lane
owns no worktree: the governor makes one per unit (`git worktree add -b <lane>/<N>-<slug>
.claude/worktrees/<unit> <base>`, the goal branch's tip, or origin/main for a goal's first unit)
and it goes when the unit lands. Paths outside every lane's scope are the governor's, and a
change to how we work (the class table in `scripts/danger.py`) is a review trigger or a decision
question (Landing). **2 lanes active, 1 worker per lane**: a third opens only when both wait on
the maintainer.

## Goals and units

A goal is about 2 days at 10,000–15,000 source lines. A new goal needs all five: a demo the
maintainer accepts; a named driver (Oka, the tutor, the dev loop, the Loom app, release); that
size; any schema change named in its spec; at most 4 goals open at once, in separate areas.
Its goal issue sits in a milestone unless filed outside on purpose: a theme with as many
goals as it needs (at most 2 milestones open), its description the theme's text, never a
checklist or estimate (those live in goal issues); `tracker.sh create|edit|close milestone`
keep it. `docs/modules/README.md` indexes them.

- **One goal issue per goal, the only issue kind:** the spec, in the shape under Issues and
  bodies. The maintainer approves it before any worker spawns (a `contracts/` change
  rendered with `scripts/render-schema.py` included) and closes it at demo acceptance.
- **A unit covers some of its goal's checklist lines** (`pr-open.sh --covers`): the
  commit header `type(#N)` names the issue and the goal PR says `Refs #N`, never
  `Closes`. A lane boundary never splits a line: the governor authorizes the
  cross-lane edits in the same commit, as a ruling (Issues and bodies). No line count
  caps a unit, and one reviewer reads it whatever its size (The unit flow). Never bundle a
  refactor with a feature. A goal's units cannot touch how we work: gate changes come only from
  a goal opened for them, and `pr-open.sh` refuses the rest. That goal carries the `gates`
  label, which the governor sets when it files the goal (`tracker.sh create goal … --label gates`)
  and only the maintainer adds later.
- **Findings and follow-ups are checklist lines on the goal issue**, never issues; there is no tracker.
- **Governor docs batch per conversation** into one unit of a goal; trivial doc
  fixes ride along with the next related unit.

## Issues and bodies

`scripts/tracker.sh` and the two PR doors refuse a breach, `scripts/tracker-guard.sh`
denies raw tracker writes, a subagent the three doors and every agent a raw push (the
maintainer pushes by hand), and `tests/test_goal_docs.py` keeps these numbers in step with the
scripts' constants.

The delete fence (`scripts/path_guard.py`) is a seatbelt for a subagent's common accidents.
It reads command text, so what a program deletes itself, or a path built at run time, passes
it (its header names what it cannot see). What enforces is Claude Code's OS sandbox, which the
maintainer turns on in their own settings; no agent changes its own permissions.

- **Issues:** one kind, the goal issue. Title at most 60
  characters, body at most 400 words. A body takes at most 3 edits; an edit that
  only ticks `[ ]` boxes is exempt (the script diffs the old body against the new).
- **The shape of a goal issue:** Why; Rules that must hold; Checklist, each line with its
  proof (the test that fails without it, on real data wherever real data exists); Tricky
  cases to test; Never; Done (`## Decided` and `## Open` optional). `tracker.sh` refuses a body
  missing a section or a checklist line without its proof.
- **No comments**, on an issue or a PR: the doors and the guard refuse one. Evidence goes
  in a PR body or `scripts/govlog.py`.
- **Word caps** live in the scripts: `MAX_MILESTONE_WORDS` (a milestone's description,
  `tracker.py`); `MAX_WRITTEN_WORDS`, `MAX_RULINGS`, `MAX_RULING` (a PR's Covers, Change and
  rulings, `pr_open.py`); `_MAX_BODY_WORDS` (a commit body, `commit-msg`). The decision file
  `pr-land.sh` takes with `--record` has its own cap, `MAX_DECISION_WORDS` (300 words), outside
  the written parts. A word is a run of ASCII non-whitespace, counted alike by hook and
  doors; markdown tokens count.
- **Rulings live in bodies.** A goal-level ruling goes into the goal issue's
  `## Decided`, a unit-level one into the goal PR body's `## Decision` (`pr-open.sh
  --ruling` on its unit, one line, verbatim). One edit carries every pending ruling: a ruling
  given by message waits for the next edit, and the judge is spawned after it. A 4th
  body edit is the maintainer's call: raise the cap or split the goal.
- **The goal PR's body is generated** when it opens (`pr-open.sh <N> --open`; `scripts/pr_open.py`
  holds its parts, and `pr-land.sh` adds the gate, the outcome and the landing sentence). After it
  opens no new unit is published, and an `--amend` regenerates Change and Verified. At most 3
  edits; `pr-land.sh` keeps the last.
- Read edit counts with `scripts/tracker.sh edits <number>` (a GraphQL query typed
  by an agent is refused); the original revision GitHub lists is no edit.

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

## Sittings and runs

A **sitting** is the maintainer and the governor reviewing state (usage and
session limits included) and setting direction. A **run** is the governor
orchestrating alone: anything unusual (a deviation, a finding, a ruling taken, a
blocker, a noteworthy outcome) goes to `scripts/govlog.py`, not into chat, and the
maintainer reviews it at the next sitting; a critical stop goes up at once, logged
with `--severity urgent`. A line parked on the maintainer does not stop a run.

Every session logs to one SQLite file under its own `--project` (`govlog.py -h`
names the file). An entry is a plain sentence, 400 characters at most (a note, 300) and a note needs `--ref`. A ruling
attributed to the maintainer carries their words (`--by maintainer --quote`). `strike` marks an
entry (the goal end's prune deletes it, after saving it in the report), and only the maintainer strikes their ruling. Only the maintainer marks an
urgent entry reviewed (`review --mark --by maintainer`), and `review` counts the unreviewed entries
the governor struck. `review --for maintainer` is the sitting's brief, and `govlog.py report --goal N` is the goal's report.
`goal-loop.md` holds the rest of the log: the record and the notes, how an entry is closed, the session start and the goal end's prune.

The same file holds each worker's resume checkpoint, the `units` table: a worker
runs `govlog.py unit set <unit> ...` after every step (`unit set -h` lists the
fields), the governor resumes from `unit list` after `unit verify`, and `unit close`
ends a row, `unit drop` one never published. A row is disposable: the work
lives on the branch and worktree. `goal-loop.md` holds the rest of a run.

## The unit flow

1. **Goal ready.** The governor files the goal issue (`tracker.sh create goal --title
   <t> --body-file <f> --milestone <theme>`);
   the maintainer approves it before anything spawns. The issue body IS the brief: a worker
   gets the issue number and its checklist lines. A meaning left open means it is not ready.
2. **Worker,** in its unit worktree, on `<lane>/<N>-<slug>` (N is the goal issue), branched from the
   goal branch's tip: code and tests in one change; the test files that cover it green (`uv run --offline pytest -q
   <files>`): the files it edits under `tests/` plus the tests of each source or script file it
   edits (`tests/test_<module>*.py`, or those that run the script), or the product group when it
   has none of those; never the full suite, which the landing runs once (step 4);
   the pre-publish checks; stage; the commit message in a file outside the tree. Report
   and stop: a worker writes no GitHub. The governor publishes with `scripts/pr-open.sh <N>
   --covers "<checklist line>" --suite "<result>" --mutation "<what you broke, and the
   test that failed>" --msg-file <f>`, plus `--ruling "<line>"` for each
   ruling it gave the worker by message. That commits the change as the unit's one commit, puts it
   on the goal branch's tip (`goal/<N>-<slug>`, the title in kebab case, made from main by the goal's
   first publish; a conflict refuses and the unit bounces), pushes the branch, ticks the covered lines (a box-only edit,
   exempt from the edit cap) and prints the unit's verdict, `review: none` or `review: needed — <reasons>`,
   then a line per decision question. The governor records the unit (`govlog.py unit set <unit> --status
   published --head-sha <sha> --review needed|none`). The door refuses a header the diff contradicts
   (`kinds.toml` decides) and a unit that touches how we work, unless the goal carries the `gates`
   label. Each pre-publish check is a recurring bounce:
   - a change a person sees (the viewer, any page) is opened in a real browser
     with realistic data: nothing in the Scope missing, nothing overflowing;
   - rows another process reads together are written in one transaction;
   - no state outlives the call that set it: values pass explicitly, never as
     instance or module state reused across cycles.

   A command a guard refuses, or a gate that blocks the change, is a stop-and-report,
   never a substitution.
3. **Governor verifies** the verdict. `review: none`: the unit stands on its tests, the one that
   fails without it and the mutation it kills. `review: needed`: a **review trigger** fired, and
   `loom-judge` runs blind over that unit's commit, once (`judge-protocol.md`):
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

   The governor hands the reviewer the reasons, with `scripts/danger.py outcome --base <the unit's
   parent> --head <the unit's commit>` (no suite, no Outcome line; a changed or removed test case
   shows there): one reviewer per unit, whatever its size, reading the diff and the checklist
   lines it covers. It posts nothing; a finding the governor confirms, or a break, bounces
   to the same worker, which stages the fix, and the governor republishes with `pr-open.sh <N> --amend`
   (the unit's commit is replaced, the later ones stay). A unit gets one review, never a re-review:
   after a bounce the governor checks each fix's named test and mutation. A unit that needs a
   review stays `published` until the governor records its outcome (`unit set <unit> --review clean`,
   or `--review bounced --status bounced`; a republished fix is `--status published --head-sha <the
   fix>`), and `unit close` ends it. The governor counts the findings it
   confirmed into the outcome as `findings=`, and breaks something the worker did not. It amends itself,
   from the unit's worktree, only when the fix is about 15 lines or fewer, makes no design choice
   and touches no path of a class in `scripts/danger.py`, and a `--ruling` records it.
4. **Landing** is decided by code alone, from what the goal's units touch.
   - **Open:** once every checklist line is ticked and every unit closed, `scripts/pr-open.sh <N>
     --open` opens the goal PR (refused while a line is unticked); it always says `Refs #N`, and the
     maintainer's demo runs on its branch. `govlog.py unit pr --goal <N> --pr <PR>` records it.
   - **Ask:** a decision question is one plain sentence a non-coder can answer yes or no, like
     "raises the tooling budget from 170 s to 200 s". Code asks one for: decision text, the words of
     `DESIGN.md`, `docs/decisions/`, `connectors/CLAUDE.md` or the charters
     `connectors/adapters/CHARTER.md` and `connectors/providers/CHARTER.md`; how we work, in prose: `docs/protocols/`, `CLAUDE.md`,
     `.claude/agents/*.md`; a cap or budget raised (`kinds.toml` totals, `tests/budget.py`, the doors'
     `MAX_*`), named with old and new; new access (credentials, scopes, signing), said as what Loom
     can now reach. `pr-land.sh` holds a goal PR with one open under `needs-maintainer`, the only label
     it sets: the questions reach the maintainer in the report, and they merge once they have answered;
     the governor resolves no hold. `--record` also holds a PR the governor distrusts
     (`--decision-file <f>`: Question, Context, Options, Recommendation).
   - **Land,** at demo acceptance: `scripts/pr-land.sh <PR> --outcome "<line>"` runs the product tests
     (those not marked `tooling`) on main plus the goal branch, and of the tooling tests the files
     `scripts/tooling_map.py` maps to what changed (`tests/test_tooling_map.py` keeps the map complete),
     plus each connector member the goal touches: the
     suite's one run per goal (the product group always, the tooling group when the goal touches
     what it covers); goal end runs the tooling group once more. The suite lock stays shared on
     purpose, so that CPU measure is honest: a worker or reviewer never points `LOOM_SUITE_LOCK`
     elsewhere. It also refuses while the main checkout is unclean or its referee files differ from
     origin/main (hooks and doors run from that checkout). It writes the outcome into the PR body,
     lists there the review triggers and any group over its CPU share, labels nothing, and merges
     with `--rebase`, pinned to the head SHA, so every unit commit stays. Then pull main and add
     follow-ups.

## Authority and harm

**Authority** is a diff that changes a decision: a decision question. A change decides by the class it
touches, read from a path's spelling alone, folded to one case: `scripts/danger.py` `CLASSES`
is the one table, and `test_every_gate_test_is_classed` guards its gate test files. A path
decides because reading a file for what changed cannot be complete; content is read only where a
miss is cheap, and that is the words of decision text (a rewrap changes none).

**Harm** is an estimate, from the rule in `scripts/danger-fit.json` over four signals of the diff:
contracts or config touched, recent churn of the touched files, a feature, a mutation
not killed (the Outcome line's): how likely a later fix is to trace back to the change, a review
trigger when over its line (ADR 0015 has the evidence). A diff with no executable file, a test included, has
the rate of such commits, not a reading of its edit. The frozen fit is the only
number: a guess is an input no code can check, so landing reads only what code computes. `run stop --reason done`
runs `scripts/danger_calibrate.py` `--check` at each goal's end (`goal-loop.md`), verifying its
counts against the retained code-index rows; a disagreement is logged; a landing never blocks on
the fit's age.

## Reports and the outcome line

The maintainer gets one plain report per goal, no per-unit ping: how to watch the demo, then each
decision question as its one sentence (or a recorded Question, Context with file:line facts,
Options with cost, Recommendation), what the reviews found, then what the loop learned.
A critical stop, or both lanes blocked on a question, goes out at once.

Every goal ends with one structured line, which `pr-land.sh` writes into the PR
body (`--record` too), so outcomes are queried, not reconstructed from prose:

```
Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95
```

`findings` is the judge's missing-proof items the governor confirmed; `mutation` is the
governor's breaks-when-broken result (`killed`, `survived`, or `none` when not run);
`fixes` is the earlier PR this one repairs, or `-`; `minutes` runs from the first worker spawn to
landing. The landing adds ` tooling=<s> product=<s>` to the line it writes: each group's CPU
from the suite's own `suite:` line, `-` for a group that did not run. The product figure and a
whole tooling run's are kept beside the governor log for the next landing's delta; a mapped subset's only shows in the line.

## Autopilot and stop rule

While nothing goes off course the governor keeps spawning workers on the open
lines of approved goal issues without asking. Off course means main red, the
efficiency check tripping or a worker's critical stop. Context is the breaker's
(`goal-loop.md`).

## Loom and its apps

Loom is high-contact: everything above applies. Apps (Oka, the tutor) are
low-ceremony, built by the dev-loop bundle (its milestone's description defines it): an app is
done when its checklist passes and the maintainer says it behaves as they want,
and it can be reopened.
