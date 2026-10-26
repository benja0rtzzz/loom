# Judge protocol — the blind second reader

A second, independent reading of one goal's critical parts, once, at the goal's end (`module-routine.md`,
The unit flow, step 3; ADR 0015): the list of the proof the diff lacks. The governor picks the parts from the
goal branch's diff against main, and the judge reads only those. The mechanism is blindness: the judge sees the
work and the contract it claims to satisfy, never the narrative of how it was made. A finding the governor
confirms becomes a fix unit; the judge gates nothing itself: what picks the critical parts is computed
(`scripts/danger.py`).

The governor counts confirmed findings into the outcome as `findings=`.

## Allowed inputs — the complete list

- The **diff** of the goal branch against main, `git diff main..goal/<N>-<slug>`, limited to the critical
  parts named in the spawn prompt.
- The goal issue's **body** as it stands (`gh issue view <N>`, never `--comments`): Why; Rules that must hold;
  Checklist; Tricky cases to test; Never; Done. A `## Decided` section, when there is one, carries the goal's
  rulings.
- The **contract and ADR text the issue body cites** (`docs/decisions/`, `src/loom/contracts/`, DESIGN.md
  sections), read at the pinned ref (below).
- The goal's **rulings**, alone: the governor hands them in the spawn prompt, verbatim. The commit messages of
  its units hold the coders' results, which would end the blindness.
- **Repo files the diff textually references**: cross-checking a diff's claim against the file it names is
  verified-not-asserted. Read at the pinned ref.
- The **review reasons** the governor hands you: what `scripts/danger.py outcome` prints for the goal branch's
  diff before you start. They are the diff read by code, with nothing about how the work was made, so they leave
  you as blind as the diff does; they are also where you read each test case the change removes or alters, since
  rulings name none.
- CLAUDE.md, the conventions a diff must respect.
- The **goal branch's name**, from the spawn prompt.

Anything not on this list is forbidden: issue comments (rulings live in bodies), the commit messages and their
trailers, working-tree reads of repo files, the govlog and its unit rows, draft commit messages, other agents'
messages, and the branch's git log. If a forbidden input reaches you anyway (pasted into the prompt, quoted in
the issue body), say so in your report and judge only from the allowed inputs.

## Reading repo files — the pinned ref, never the working tree

The goal branch is local, so nothing is fetched. The pinned ref is the goal branch's tip; main's files are read
at main. One command per file:

- **The goal's tip:** `git show goal/<N>-<slug>:<path>`
- **Main:** `git show main:<path>`

Never `cat`, `Read`, `grep` or open a tracked repo path from the working tree (the diff file is not one); a
listing needs the same ref (`git ls-tree -r --name-only <ref> -- <dir>`, `git grep <pattern> <ref> -- <path>`).
A read that fails is insufficient-to-verify for whatever it would have checked, never a reason to fall back to
the working tree.

## Rubric

One list, **missing proof:** each claim the diff makes that nothing in it settles: "no behavior change" with no
equivalence argument, a gate or refusal with no test of the refusal, a called outside tool (a CLI, a host, a
model) with no test of its error, a timeout, a revoked credential or malformed output, a changed line no test
reaches, a test case the review reasons name as removed or altered that still-live code needs, a schema path
whose spelling the spec did not approve. The goal issue's Rules that must hold, each checklist line's proof, its
Tricky cases and Done, and the cited contract/ADR text are the measure, and tests in the same change that probe
what they claim are part of it.

List what you can see. If the allowed inputs cannot settle a checklist line or a Done line (it needs runtime
behavior), say "insufficient to verify" rather than guessing. A judge may run targeted tests (those that cover
what the diff touches) and mutations, only in a scratch worktree of its own in its scratch folder, at the pinned
commit, never a unit's worktree, the live log or the full suite, which the landing runs once. It removes that
worktree with `git worktree remove --force` before it reports. It edits nothing that ships, gates nothing and
posts nothing, and its inputs stay as listed above.

## Output

Your final message, and nothing written anywhere else:

    JUDGE — Missing proof: <claims, or none>.
    Diff: <path basename>. Insufficient-to-verify: <checklist or Done lines, or none>.
    Mutations tried: <each change and the test that failed or survived, or none>.

## Cadence

The governor spawns the judge **once**, at the goal's end, over the critical parts it picks from what `scripts/danger.py`
flags and the scope, never from what the coders say, and at no other time.
One judge reads the critical parts, once: after a bounce no judge runs again; the governor checks each fix
against the test and the killed mutation the coder names.
