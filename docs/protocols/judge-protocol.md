# Judge protocol — the blind second reader

A second, independent reading of a unit that carries a review trigger (`module-routine.md`, The unit
flow; ADR 0015): the list of the proof the diff lacks. The judge runs only on a trigger, over that unit's
commit, once; a unit with none lands on its tests alone. The mechanism is blindness: the judge sees the
work and the contract it claims to satisfy, never the narrative of how it was made. A finding the
governor confirms bounces the unit; the judge gates nothing itself: what asks for a review or the
maintainer is computed (`scripts/danger.py`).

The governor counts the findings it confirmed into the goal's outcome line as
`findings=`, which `pr-land.sh` writes into the PR body.

## Allowed inputs — the complete list

- The unit's **diff**, at the file path given in the spawn prompt: its one commit against the commit
  before it on the goal branch.
- The goal issue's **body** as it stands (`gh issue view <N>`, never
  `--comments`): Why; Rules that must hold; Checklist; Tricky cases to test; Never; Done. A `## Decided`
  section, when there is one, carries the goal's rulings.
- The **contract and ADR text the issue body cites** (`docs/decisions/`,
  `src/loom/contracts/`, DESIGN.md sections), read at the pinned ref (below).
- The unit's **rulings**, alone: the governor hands them in the spawn prompt, verbatim. The rest of its
  commit message holds the worker's results, which would end the blindness.
- **Repo files the diff textually references**: cross-checking a diff's claim
  against the file it names is verified-not-asserted. Read at the pinned ref.
- The **review reasons** the governor hands you: what `scripts/danger.py outcome` prints for the unit's diff
  before you start. They are the diff read by code, with nothing about how the work
  was made, so they leave you as blind as the diff does; they are also where you read each test case the
  change removes or alters, since rulings name none.
- CLAUDE.md, the conventions a diff must respect.
- The unit's **commit SHA and the goal branch**, from the spawn prompt.

Anything not on this list is forbidden: issue comments (rulings live in bodies),
the commit message and its trailers, the goal PR, working-tree reads of repo files,
the govlog and its unit rows, draft commit messages, other agents' messages, and
the branch's git log. If a forbidden input reaches you anyway (pasted into the
prompt, quoted in the issue body), say so in your report and judge only from the
allowed inputs.

## Reading repo files — the pinned ref, never the working tree

The working tree lags origin by several landings (a judge once called a passing
test broken from a stale copy). Read every repo file from a fetched commit,
one command per file:

- **A unit's commit is named:** `git fetch -q origin <goal branch> && git show <sha>:<path>`
- **No commit:** `git fetch -q origin && git show origin/main:<path>`

Never `cat`, `Read`, `grep` or open a tracked repo path from the working tree (the
diff file is not one); a listing needs the same ref (`git ls-tree -r --name-only
<ref> -- <dir>`, `git grep <pattern> <ref> -- <path>`). A fetch that fails is
insufficient-to-verify for whatever it would have checked, never a reason to fall
back to the working tree.

## Rubric

One list, **missing proof:** each claim the diff makes that nothing in it settles: "no
behavior change" with no equivalence argument, a gate or refusal with no test of the
refusal, a changed line no test reaches, a test case the review reasons name as removed or
altered that still-live code needs, a schema path whose spelling the spec did not approve. The
goal issue's Rules that must hold, each checklist line's proof, its Tricky cases and Done, and the cited
contract/ADR text are the measure, and tests in the same change
that probe what they claim are part of it.

List what you can see. If the allowed inputs cannot settle a checklist line or a Done line (it needs
runtime behavior), say "insufficient to verify" rather than guessing. A judge may run targeted tests
(those that cover what the diff touches) and mutations, only in a scratch worktree of its own in its
scratch folder, at the pinned commit, never the unit's worktree, the live log or the full suite, which
the landing runs once. It removes that worktree with `git worktree remove --force` before it reports. It edits nothing that ships, gates nothing and posts nothing, and
its inputs stay as listed above.

## Output

Your final message, and nothing written anywhere else:

    JUDGE — Missing proof: <claims, or none>.
    Diff: <path basename>. Insufficient-to-verify: <checklist or Done lines, or none>.
    Mutations tried: <each change and the test that failed or survived, or none>.

## Cadence

The governor spawns the judge for **every** unit whose verdict reads `review: needed`, and for no
other: code decides when to be judged, because discretion would let the judged party choose.
One judge reads a unit, whatever its size (`module-routine.md`), once: after a bounce no judge runs
again; the governor checks each fix against the test and the killed mutation the worker names.
