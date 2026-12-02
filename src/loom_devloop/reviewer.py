"""``judge``: the dev loop's reviewer is the blind judge (`.claude/agents/loom-judge.md`, `docs/protocols/judge-protocol.md`), run once for the goal.

The reviewer child's model proposes `judge` with no parameter, because which units to judge is not its word: this handler reads the
parent's log (its Agent API) for the goal's critical units, each one whose newest record is a verdict saying `critical`. The review runs
once, at the goal's end (ADR 0015 rule 2): when any review record already exists this handler judges nothing, and the parent's `review`
condition refuses the same. It records each unit `reviewing` (work in flight is state), reads each unit's commit, which its verdict names
(found by its `Unit:` trailer), and makes one scratch at the goal branch's tip: the tip's tree in a fresh repository of one commit with a
synthetic message, so the harness has a git worktree to read and the judge reads no worker's commit message. Each
critical unit's diff goes into that worktree whole as a file, never into the prompt, which would cut it. A Claude Code harness runs there
with the judge's role and the judge's allowed inputs only: the diffs, the review reasons, the units' rulings, the goal issue's body. It
edits nothing that ships. It reports one `review` record per unit, `reviewed_clean` or `reviewed_findings` with the findings; the parent
confirms the findings and bounces each unit to a fresh fixer. A review that does not finish gives every unit back (`critical`): it is no review.
"""

from __future__ import annotations

import os
import re
import shutil
import tarfile
from pathlib import Path
from typing import Any

from loom.harness import ClaudeCodeHarness, HarnessRun, HarnessRunFailed, HarnessUnavailable
from loom.tools.children import Parent, report_to_parent

from . import log, proc, records
from .proc import DevloopError

__all__ = ["judge", "parse_verdicts"]

MODEL = "sonnet"
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
SCRATCH_MESSAGE = "review scratch: goal tree"  # the scratch's one commit: the only message the judge's git log can show
DIFF_SUFFIX = ".diff"  # each critical unit's whole diff, at the top of the scratch worktree: `<worktree name>.diff`

TASK = """{role}

Loom hands you the allowed inputs below, and nothing else. There is no network. Your worktree is a scratch checkout of goal #{goal}'s
branch at its tip: the tree that holds every unit's change. Read repo files from it (the judge protocol, the ADRs the issue cites, the
files the diffs reference), and run tests and mutations only here. Edit nothing that ships.

The goal's critical units, one diff each, whole, as files at the top of this worktree (each diff is its unit's one commit against the
commit before it). Read every diff, as many reads as it takes:
{diffs}

Review reasons per unit (read by code from the diffs):
{reasons}

The units' rulings:
{rulings}

The goal issue's body as it stands:
{body}

End with ONE JSON object as your whole final message, nothing around it, one entry for each unit above:
{{"units": [{{"unit": "<the unit's name, verbatim>", "findings": ["<one missing proof each, or an empty list>"], "mutations": ["<each mutation you tried>"]}}]}}"""


def role_of(text: str) -> str:
    """The judge's role: the body of its agent definition, without the frontmatter."""
    return _FRONTMATTER.sub("", text, count=1).strip()


def _verdict(entry: Any) -> tuple[list[str], list[str]] | None:
    """(findings, mutations) of one unit's entry in the judge's answer, or None when the entry is not that."""
    if not isinstance(entry, dict):
        return None
    findings, mutations = entry.get("findings"), entry.get("mutations", [])
    if isinstance(findings, list) and isinstance(mutations, list) and all(isinstance(x, str) for x in (*findings, *mutations)):
        return findings, mutations
    return None


def parse_verdicts(message: str, units: list[str]) -> dict[str, tuple[list[str], list[str], bool]]:
    """Each unit's (findings, mutations, parsed) from the judge's final message. A unit with no readable entry, and a message that is
    not the JSON it was asked for, is one finding, whole: an unreadable verdict is never a clean one."""
    try:
        entries = records.parse_json(message)["units"]
    except (ValueError, KeyError, TypeError, AttributeError):
        entries = None
    if not isinstance(entries, list):
        whole = f"the judge's final message was not the JSON verdict: {message.strip()[:1500]}"
        return {unit: ([whole], [], False) for unit in units}
    given = {e["unit"]: _verdict(e) for e in entries if isinstance(e, dict) and isinstance(e.get("unit"), str)}
    return {unit: (*given[unit], True) if given.get(unit) else ([f"the judge gave no readable verdict for {unit}"], [], False)
            for unit in units}


async def _issue_body(root: Path, goal: int) -> str:
    done = await proc.run([os.environ.get("GH") or "gh", "issue", "view", str(goal), "--json", "body", "--jq", ".body"], cwd=root, timeout=120.0)
    if done.code:
        raise DevloopError(f"could not read the body of goal #{goal} (gh issue view): {done.err.strip()[-200:]}")
    return done.out.strip()


async def judge(parent: Parent | None = None) -> dict[str, Any]:
    if parent is None:
        raise DevloopError("this agent was spawned with no parent to read: there is no log to find the goal's review in")
    found = await log.history(parent)
    if any(r["kind"] == records.REVIEW for r in found):
        raise DevloopError("the goal was reviewed already, once: ADR 0015 rule 2 gives it no second review")
    critical = [(unit, rec) for unit, rec in log.newest(found).items() if rec["state"] == records.CRITICAL]
    if not critical:
        raise DevloopError("no unit of the goal stands critical, so there is nothing to review")
    if missing := [unit for unit, rec in critical if not rec.get("sha")]:
        raise DevloopError(f"the verdict of {', '.join(missing)} names no commit (none carried its Unit: trailer), so there is nothing to read")
    root = proc.checkout()
    try:
        await report_to_parent([records.record(records.CLAIM, unit, records.REVIEWING, sha=rec["sha"]) for unit, rec in critical], parent=parent)
        return await _judge(parent, root, critical, records.parse_unit(critical[0][0])[1])
    except BaseException:  # a review that did not finish gives the units back (a stop while the claim is sent included): no review, no finding
        released = [records.record(records.CLAIM, unit, records.CRITICAL, released=True, **_fields(rec)) for unit, rec in critical]
        try:
            await report_to_parent(released, parent=parent)
        except Exception:
            pass
        raise


def _fields(rec: dict[str, Any]) -> dict[str, Any]:
    """A verdict's fields, without the ones a record carries of its own."""
    return {k: v for k, v in rec.items() if k not in ("id", "kind", "unit", "state", "at", "released")}


async def _judge(parent: Parent, root: Path, critical: list[tuple[str, dict[str, Any]]], goal: int) -> dict[str, Any]:
    tip = await proc.goal_branch(root, goal)
    if tip is None:
        raise DevloopError(f"goal #{goal} has no goal branch to review")
    scratch = root / proc.WORKTREES / f"review-{goal}"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    tarball = scratch.parent / f"review-{goal}.tar"
    try:
        await proc.git("archive", "--format=tar", "-o", str(tarball), tip, cwd=root)
        with tarfile.open(tarball) as archive:
            archive.extractall(scratch, filter="tar")  # git archive names only; a link is kept, as a worktree keeps it
        tarball.unlink()
        await proc.git("init", "-q", cwd=scratch)
        await proc.git("add", "--all", cwd=scratch)
        await proc.git("-c", "user.name=loom", "-c", "user.email=loom@localhost", "-c", "commit.gpgsign=false",
                       "commit", "-q", "--allow-empty", "-m", SCRATCH_MESSAGE, cwd=scratch)
        diffs, rulings, reasons = [], [], []
        for unit, rec in critical:
            sha = rec["sha"]
            name = records.worktree_of(unit)
            (scratch / f"{name}{DIFF_SUFFIX}").write_text(await proc.git(
                "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", f"{sha}^", sha, cwd=root))
            diffs.append(f"- {name}{DIFF_SUFFIX} (unit {unit})")
            message = await proc.git("show", "-s", "--format=%B", sha, cwd=root)
            rulings += [f"- {unit}: {line}" for line in message.splitlines() if line.startswith("Ruling: ")]
            reasons += [f"- {unit}: {r}" for r in rec.get("reasons", [])]
        task = TASK.format(
            role=role_of((root / ".claude" / "agents" / "loom-judge.md").read_text()), goal=goal, diffs="\n".join(diffs),
            reasons="\n".join(reasons) or "(none)", rulings="\n".join(rulings) or "(none)", body=await _issue_body(root, goal),
        )
        harness = ClaudeCodeHarness(model=MODEL, plugin_dir=root / proc.PLUGIN, events=(parent.api, parent.adapter, log.token()))
        try:
            await harness.probe()
            result = await harness.run(HarnessRun(task=task, workspace=scratch))
        except (HarnessRunFailed, HarnessUnavailable) as exc:
            raise DevloopError(f"the goal #{goal} review did not finish ({exc}); its units stay critical and unreviewed") from exc
    finally:
        tarball.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)
    verdicts = parse_verdicts(result.message, [unit for unit, _ in critical])
    usage = {"tokens": result.usage.tokens.model_dump(), "cost": result.usage.report.get("total_cost_usd")} if result.usage else None
    reports = []
    for unit, rec in critical:
        findings, mutations, parsed = verdicts[unit]
        state = records.REVIEWED_FINDINGS if findings else records.REVIEWED_CLEAN
        reports.append(records.record(records.REVIEW, unit, state, sha=rec["sha"], findings=findings, mutations=mutations, parsed=parsed,
                                      session=result.session, usage=usage))
    await report_to_parent(reports, parent=parent)
    return {"goal": goal, "units": {r["unit"]: r["state"] for r in reports}, "findings": sum(len(r["findings"]) for r in reports)}
