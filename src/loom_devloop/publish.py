"""``publish``: the dev loop's parent publishes the unit that waited longest, and records the door's verdict.

The parent's model proposes `publish` for goal N and nothing else: which unit is not its word. This handler reads the parent's log
for the unit whose newest record is a worker's `reported` and works from that record, never from a worker's words. It runs the unit's
covering tests (its test files; for a connectors member that member's suite through `--package`, connectors/CLAUDE.md) under the OS
sandbox (`sandbox`), because they are the worker's code: no network, no Loom address in their environment, writes only
in the worktree and two folders made for the run. Loom copies what pytest wrote into the folder the suite-results tap reads
(`RESULTS`), where they cannot write. A run passes only when pytest exited 0, its file is whole, nothing failed and at least one test
passed. The publish door is then run from the worktree, and its answer is recorded as a `verdict` record, tied to the unit's commit,
found by its `Unit:` trailer in the git tap's `commits` stream. A door that exits non-zero is never clean: `refused`, `pushed` only if
it had pushed (it fails after, when it cannot tick the boxes), so the retry amends. Once the goal's PR is open (the log's pull request
observations say so) every unit is published with `--amend`, the only way the door takes one then (ADR 0015 rule 1). A unit whose tests or
door refuse goes back to its worker through `bounce`. A unit already reviewed whose amended publish is still `review: needed` is `fixed`:
one review per unit (ADR 0015 rule 2).
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from xml.etree import ElementTree

from loom.tools.children import Parent

from . import log, proc, records, sandbox
from .proc import DevloopError

__all__ = ["publish"]

RESULTS = Path(".loom") / "devloop" / "results"  # the suite-results tap's folder; the bundle's tap argv names the same one
GIT_TAP = ["loom-tap-git", "--repo", "."]  # the bundle's git adapter, run again here to find the commit
TESTS_TIMEOUT = 1800.0
_PUBLISHED = re.compile(r"^pr-open: (published|amended) unit '([^']+)' as ([0-9a-f]+) on (\S+?)\.$", re.MULTILINE)
_REVIEW = re.compile(r"^review: (none|needed)(?: — (.*))?$", re.MULTILINE)
_HOLD = re.compile(r"^Hold [a-z]: .*$", re.MULTILINE)


def one_line(text: str, cap: int) -> str:
    return " ".join(text.split())[:cap]


def covering_tests(worktree: Path, paths: list[str]) -> list[str]:
    """The root suite's test files that cover a change (module-routine.md, the unit flow): the test files it touches, and for each
    Python file it touches the `tests/test_<name>*.py` files that exist. A connectors member's files are its own suite's
    (`member_suites`), never the root's. Sorted, each once."""
    found: set[str] = set()
    for path in paths:
        name = Path(path).name
        if path.startswith("tests/") and name.startswith("test_") and name.endswith(".py") and (worktree / path).is_file():
            found.add(path)
        elif name.endswith(".py") and not path.startswith("connectors/"):
            found |= {str(p.relative_to(worktree)) for p in (worktree / "tests").glob(f"test_{Path(name).stem}*.py")}
    return sorted(found)


def member_suites(worktree: Path, paths: list[str]) -> list[tuple[str, str]]:
    """The connectors members a change touches that have a suite: (package name, tests folder) for each `connectors/<kind>/<name>/`
    path (connectors/CLAUDE.md: a member's suite runs through `--package`, and the root suite never collects it). Sorted, each once."""
    found: set[tuple[str, str]] = set()
    for path in paths:
        parts = Path(path).parts
        if len(parts) < 4 or parts[0] != "connectors" or parts[1] not in ("adapters", "providers"):
            continue
        member = worktree.joinpath(*parts[:3])
        manifest = member / "pyproject.toml"
        if not (member / "tests").is_dir() or not manifest.is_file():
            continue
        try:
            name = tomllib.loads(manifest.read_text())["project"]["name"]
        except (OSError, ValueError, KeyError):
            continue
        found.add((name, "/".join((*parts[:3], "tests"))))
    return sorted(found)


@dataclass(frozen=True)
class Suite:
    """One pytest run of a unit's covering tests: the argv after `pytest -q` and the name of its JUnit file."""

    files: list[str]
    package: str | None
    file: str  # the JUnit file's name, in RESULTS


def suites(worktree: Path, name: str, paths: list[str]) -> list[Suite]:
    """The runs that cover a change: the root suite's covering files (if any), then one per connectors member it touches."""
    root = covering_tests(worktree, paths)
    return [*([Suite(root, None, f"{name}.xml")] if root else []),
            *(Suite([folder], package, f"{name}--{package}.xml") for package, folder in member_suites(worktree, paths))]


def read_suite(xml: Path) -> tuple[int, int, int] | None:
    """(passed, failed, skipped) from the JUnit file pytest wrote, or None when there is none or it is not a whole report."""
    try:
        root = ElementTree.parse(xml).getroot()
    except (ElementTree.ParseError, OSError):
        return None
    suites = [root] if root.tag == "testsuite" else [s for s in root if s.tag == "testsuite"]
    if not suites:
        return None
    total, failed, skipped = (sum(int(s.get(key, 0)) for s in suites) for key in ("tests", "failures", "skipped"))
    failed += sum(int(s.get("errors", 0)) for s in suites)
    return max(0, total - failed - skipped), failed, skipped


def read_door(out: str) -> dict[str, Any] | None:
    """What the publish door said, or None when it did not publish. `review` is `needed`, `none`, or `unreadable` when a
    published unit's answer has no review line (which is then reviewed, never taken as clean)."""
    found = _PUBLISHED.search(out)
    if found is None:
        return None
    review = _REVIEW.search(out)
    reasons = [r.strip() for r in review[2].split(";")] if review and review[2] else []
    return {"amended": found[1] == "amended", "door_sha": found[3], "branch": found[4], "review": review[1] if review else "unreadable",
            "reasons": reasons or ([] if review else ["the door printed no review line"]), "questions": _HOLD.findall(out)}


async def commit_of(root: Path, unit: str, door_sha: str) -> str | None:
    """The unit's commit on the goal's branch: the git tap's `commits` stream, the records whose `Unit:` trailer is the unit,
    the one the door's short sha starts. None when the tap does not show it."""
    done = await proc.run(GIT_TAP, cwd=root, timeout=300.0)
    for line in done.out.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        commit = message.get("record") if message.get("type") == "RECORD" and message.get("stream") == "commits" else None
        if commit and unit in commit.get("trailers", {}).get("Unit", []) and commit["sha"].startswith(door_sha):
            return commit["sha"]
    return None


async def refuse(own: Parent, unit: str, reason: str, *, pushed: bool = False, **more: Any) -> dict[str, Any]:
    await log.post(own, records.record(records.VERDICT, unit, records.REFUSED, pushed=pushed, reason=reason[-900:], **more))
    return {"unit": unit, "state": records.REFUSED, "reason": reason[-300:]}


def passed(counts: tuple[int, int, int] | None, code: int) -> bool:
    """Whether a run is a pass: pytest exited 0 (whatever its file says), the file is whole and holds no failure, and at least one
    test passed (a run of skips alone proves nothing)."""
    return counts is not None and code == 0 and counts[1] == 0 and counts[0] > 0


class Ran(NamedTuple):
    why: str | None  # None when every suite passed, else why one did not
    tests: list[str]  # the covering files
    passed: int
    skipped: int


async def run_suites(
    root: Path | None, worktree: Path, name: str, runs: list[Suite], scratch: Path, *, timeout: float | None = None, sealed: bool = False,
) -> Ran:
    """Run each suite confined and copy what pytest wrote to `RESULTS` of the checkout `root` (stale files of this unit gone first,
    so an earlier result is never read as this run's). A `root` of None copies nothing: a check no one publishes from (a native
    worker's own, `loom_devloop.native`) must not write where the suite-results tap reads. `timeout` bounds each suite, `TESTS_TIMEOUT`
    by default. `sealed` is for tests a model wrote itself: an environment of what a test run needs (`proc.sealed_env`), the worktree's
    git read-only, Loom's secret store and the user's login files unreadable (`sandbox.credential_places`) and no other process
    inspectable (its environment would hold Loom's keys)."""
    results = root / RESULTS if root is not None else None
    if results is not None:
        results.mkdir(parents=True, exist_ok=True)
        for stale in (*results.glob(f"{name}.xml"), *results.glob(f"{name}--*.xml")):
            stale.unlink()
    tmp, junit = scratch / "tmp", scratch / "junit"
    tmp.mkdir()
    junit.mkdir()
    writable = [p for p in (worktree, tmp, junit, sandbox.uv_cache()) if p is not None]
    tests = [f for run in runs for f in run.files]
    total = skipped = 0
    for run in runs:
        xml = junit / run.file
        pytest = ["pytest", "-q", "-p", "no:cacheprovider", *run.files, f"--junitxml={xml}"]
        argv = ["uv", "run", "--offline", *(["--package", run.package] if run.package else []), *pytest]
        bound = {"read_only": [worktree / ".git"], "unreadable": sandbox.credential_places(), "private_processes": True} if sealed else {}
        confined = await sandbox.confine(argv, writable=writable, **bound)
        env = proc.sealed_env(tmp) if sealed else proc.tests_env(tmp)
        ran = await proc.run(confined, cwd=worktree, env=env, timeout=timeout or TESTS_TIMEOUT)
        counts = read_suite(xml)
        if counts is not None and results is not None:
            shutil.copyfile(xml, results / run.file)  # Loom's copy lands where the tests cannot write
        if not passed(counts, ran.code):
            what = f"member suite {run.package}" if run.package else "covering tests"
            return Ran(f"the {what} did not pass (exit {ran.code}, passed/failed/skipped {counts}): {(ran.out + ran.err).strip()[-600:]}", tests, total, skipped)
        total += counts[0]
        skipped += counts[2]
    return Ran(None, tests, total, skipped)


async def publish(goal: int) -> dict[str, Any]:
    root, own = proc.checkout(), log.own()
    ready = [(unit, rec) for unit, rec in (await log.states(own)).items() if rec["state"] == records.REPORTED and records.parse_unit(unit)[1] == goal]
    if not ready:
        raise DevloopError(f"no unit of goal #{goal} stands reported, so there is nothing to publish")
    unit, report = ready[0]
    name = records.worktree_of(unit)
    worktree = root / proc.WORKTREES / name
    if not worktree.is_dir():
        raise DevloopError(f"the worktree of {unit} is gone ({worktree})")
    history = await log.history(own, unit)
    amend = any(r["kind"] == records.VERDICT and r.get("pushed") for r in history) or await log.pr_open(own, goal)
    reviewed = any(r["kind"] == records.REVIEW and r["state"] in (records.REVIEWED_CLEAN, records.REVIEWED_FINDINGS) for r in history)

    runs = suites(worktree, name, report["paths"])
    if not runs:
        return await refuse(own, unit, f"no test file covers the change ({len(report['paths'])} path(s)): a unit lands on its tests")
    scratch = Path(tempfile.mkdtemp(prefix="devloop-"))  # outside every worktree
    try:
        why, tests, count, skipped = await run_suites(root, worktree, name, runs, scratch)
        members = [run.package for run in runs if run.package]
        suite = (f"{count} passed" + (f", {skipped} skipped" if skipped else "") + f" in {len(tests)} covering file(s)"
                 + (f" and member suite(s) {', '.join(members)}" if members else ""))
        if why is not None:
            return await refuse(own, unit, why, tests=tests)

        message = scratch / "message.txt"
        message.write_text(report["commit_message"].rstrip("\n") + "\n", encoding="utf-8")
        door = [root / "scripts" / proc.OPEN_DOOR, str(goal), "--msg-file", message, "--suite", one_line(suite, 120),
                "--mutation", one_line(report["mutation"], 200), *(a for c in report["covers"] for a in ("--covers", one_line(c, 200))),
                *(["--amend"] if amend else [])]
        done = await proc.run(door, cwd=worktree, timeout=900.0)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    said = read_door(done.out)
    if said is None or done.code:
        # (The door prints its verdict before it ticks the boxes: a non-zero exit after "published" has pushed the commit, so the
        # retry amends; it is never a clean verdict.)
        words = (done.err or done.out).strip()
        return await refuse(own, unit, f"the door exited {done.code}: {words}" if said else words, pushed=said is not None, tests=tests, suite=suite)

    sha = await commit_of(root, unit, said["door_sha"])
    state = records.CLEAN if said["review"] == "none" else records.FIXED if reviewed else records.NEEDS_REVIEW
    verdict = records.record(records.VERDICT, unit, state, pushed=True, sha=sha, tied=sha is not None, tests=tests, suite=suite, reviewed=reviewed, **said)
    await log.post(own, verdict)
    return {"unit": unit, "state": state, "review": said["review"], "sha": sha, "questions": said["questions"], "amended": amend}
