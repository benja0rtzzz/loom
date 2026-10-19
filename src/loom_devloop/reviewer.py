"""``judge``: the dev loop's reviewer is the blind judge (`.claude/agents/loom-judge.md`, `docs/protocols/judge-protocol.md`).

The reviewer child's model proposes `judge` with no parameter, because which unit to judge is not its word: this handler reads
the parent's log (its Agent API) for the units whose newest record is a verdict saying `review: needed` and that no review has
finished (a unit gets one review, never a second: ADR 0015 rule 2) and takes the one that has waited longest, so a request for a
review nobody's verdict calls for fails here, as the parent's gate refuses it there. It records the unit `reviewing` (work in
flight is state), reads the unit's commit, which the verdict names (found by its `Unit:` trailer), and makes a scratch worktree of
the commit BEFORE it with the unit's change applied and staged: the unit's tree, and a `git log` that holds nothing the worker
wrote about it. The unit's diff goes into that worktree whole as a file, never into the prompt, which would cut it. A Claude Code
harness runs there with the judge's role and the judge's allowed inputs only: the diff, the review reasons, the unit's rulings, the
goal issue's body. The harness is bound as every harness is; the scratch worktree is its to write in and goes with the call. It
reports `reviewed_clean` or `reviewed_findings` with the findings; the parent decides which to confirm and bounce. A review that
does not finish gives the unit back (`needs_review`) and is no review.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from loom.harness import ClaudeCodeHarness, HarnessRun, HarnessRunFailed, HarnessUnavailable
from loom.tools.children import Parent, report_to_parent

from . import log, proc, records
from .proc import DevloopError

__all__ = ["judge"]

MODEL = "sonnet"
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
DIFF_FILE = "unit.diff"  # at the top of the scratch worktree: the unit's whole diff

TASK = """{role}

Loom hands you the allowed inputs below, and nothing else. There is no network. Your worktree is a scratch checkout of the unit's tree
for goal #{goal}: the commit before the unit on the goal branch, with the unit's change applied and staged. It is the pinned ref your
role names: read repo files from it (the judge protocol, the ADRs the issue cites, the files the diff references), and run tests and
mutations only here.

The unit's diff, whole, is the file `{diff_file}` at the top of this worktree (its one commit against the commit before it, untracked
here): read all of it, as many reads as it takes.

Review reasons (the diff read by code):
{reasons}

The unit's rulings:
{rulings}

The goal issue's body as it stands:
{body}

End with ONE JSON object as your whole final message, nothing around it:
{{"findings": ["<one missing proof each, or an empty list>"], "mutations": ["<each mutation you tried>"]}}"""


def role_of(text: str) -> str:
    """The judge's role: the body of its agent definition, without the frontmatter."""
    return _FRONTMATTER.sub("", text, count=1).strip()


def parse_findings(message: str) -> tuple[list[str], list[str], bool]:
    """(findings, mutations, parsed) from the judge's final message. A message that is not the JSON it was asked for is one
    finding, whole: an unreadable verdict is never a clean one."""
    try:
        found = records.parse_json(message)
        findings, mutations = found["findings"], found.get("mutations", [])
        if isinstance(findings, list) and isinstance(mutations, list) and all(isinstance(x, str) for x in (*findings, *mutations)):
            return findings, mutations, True
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return [f"the judge's final message was not the JSON verdict: {message.strip()[:1500]}"], [], False


async def _issue_body(root: Path, goal: int) -> str:
    done = await proc.run([os.environ.get("GH") or "gh", "issue", "view", str(goal), "--json", "body", "--jq", ".body"], cwd=root, timeout=120.0)
    if done.code:
        raise DevloopError(f"could not read the body of goal #{goal} (gh issue view): {done.err.strip()[-200:]}")
    return done.out.strip()


async def judge(parent: Parent | None = None) -> dict[str, Any]:
    if parent is None:
        raise DevloopError("this agent was spawned with no parent to read: there is no log to find a review due in")
    found = await log.history(parent)
    reviewed = {r["unit"] for r in found if r["kind"] == records.REVIEW and r["state"] in (records.REVIEWED_CLEAN, records.REVIEWED_FINDINGS)}
    due = [(unit, rec) for unit, rec in log.newest(found).items() if rec["state"] == records.NEEDS_REVIEW and unit not in reviewed]
    if not due:
        raise DevloopError("no unit's newest verdict says review: needed and no review has finished, so there is nothing to judge")
    unit, verdict = due[0]
    sha, goal, root = verdict.get("sha"), records.parse_unit(unit)[1], proc.checkout()
    if not sha:
        raise DevloopError(f"the verdict of {unit} names no commit (none carried its Unit: trailer), so there is nothing to read")
    try:
        await report_to_parent([records.record(records.CLAIM, unit, records.REVIEWING, sha=sha)], parent=parent)
        return await _judge(parent, root, unit, verdict, sha, goal)
    except BaseException:  # a review that did not finish gives the unit back (a stop while the claim is sent included): it is not a clean review and not a finding
        released = {k: v for k, v in verdict.items() if k not in ("id", "kind", "unit", "state", "at", "released")}
        try:
            await report_to_parent([records.record(records.CLAIM, unit, records.NEEDS_REVIEW, released=True, **released)], parent=parent)
        except Exception:
            pass
        raise


async def _judge(parent: Parent, root: Path, unit: str, verdict: dict[str, Any], sha: str, goal: int) -> dict[str, Any]:
    message = await proc.git("show", "-s", "--format=%B", sha, cwd=root)
    rulings = "\n".join(line for line in message.splitlines() if line.startswith("Ruling: ")) or "(none)"
    task = TASK.format(
        role=role_of((root / ".claude" / "agents" / "loom-judge.md").read_text()), goal=goal, diff_file=DIFF_FILE,
        reasons="\n".join(f"- {r}" for r in verdict.get("reasons", [])) or "(none)", rulings=rulings, body=await _issue_body(root, goal),
    )
    scratch = root / proc.WORKTREES / f"review-{records.worktree_of(unit)}"
    if scratch.exists():
        await proc.git("worktree", "remove", "--force", str(scratch), cwd=root)
    await proc.git("worktree", "add", "--detach", "-q", str(scratch), f"{sha}^", cwd=root)
    try:
        with tempfile.TemporaryDirectory(prefix="devloop-") as aside:  # the diff is applied from outside the tree, then put in it
            diff = Path(aside) / DIFF_FILE
            diff.write_text(await proc.git("diff", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", f"{sha}^", sha, cwd=root))
            await proc.git("apply", "--index", "--whitespace=nowarn", str(diff), cwd=scratch)
            shutil.copyfile(diff, scratch / DIFF_FILE)
        harness = ClaudeCodeHarness(model=MODEL, plugin_dir=root / proc.PLUGIN, events=(parent.api, parent.adapter))
        try:
            await harness.probe()
            result = await harness.run(HarnessRun(task=task, workspace=scratch))
        except (HarnessRunFailed, HarnessUnavailable) as exc:
            raise DevloopError(f"the judge of {unit} did not finish ({exc}); its verdict stays unreviewed") from exc
    finally:
        await proc.git("worktree", "remove", "--force", str(scratch), cwd=root)
    findings, mutations, parsed = parse_findings(result.message)
    state = records.REVIEWED_FINDINGS if findings else records.REVIEWED_CLEAN
    usage = {"tokens": result.usage.tokens.model_dump(), "cost": result.usage.report.get("total_cost_usd")} if result.usage else None
    report = records.record(records.REVIEW, unit, state, sha=sha, findings=findings, mutations=mutations, parsed=parsed, session=result.session, usage=usage)
    await report_to_parent([report], parent=parent)
    return {"unit": unit, "state": state, "findings": len(findings)}
