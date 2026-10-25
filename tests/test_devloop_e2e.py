"""The dev loop whole: the parent bundle served as the API server serves it, its worker and reviewer as the children the engine
starts inside it, a temporary repository with a bare origin, the real publish door over `GH` and `DANGER_BIN` stubs, the real GitHub
tap over a loopback API in GitHub's shapes, and a stand-in `claude` function for every model and harness call
(`tests/devloop_support.py`).

What these prove is what only the whole proves; the handlers' own cases are in `tests/test_devloop_handlers.py`, the bundles'
in `tests/test_devloop_bundles.py`. Every wait is bounded, and the children a test starts are stopped with it, the ones the parent
detached too: a test fails if a child's lock is still held after it.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess

import httpx
import pytest

from .children_support import Host
from .devloop_support import (
    DEMO_EDITS, GOAL_BRANCH, GOAL_TITLE, HOLD_LABEL, UNIT, WORKTREE, World, bounce, proposal, review_request, start_worker, the_report, together,
    verdict_of, work,
)
from .doors import CHECKLIST, GOOD_VIEW, lane_template_for, outcome_text
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


@pytest.fixture(scope="module")
def lane_template(tmp_path_factory):
    return lane_template_for(tmp_path_factory)


@pytest.fixture(scope="module")
def host():
    with Host() as served:  # the file's one Loom server: each world serves its own parent from it
        yield served


def serve(tmp_path, lane_template, host, monkeypatch, **options):
    """A world for a test, stopped with it; it fails the test if a child of the world is left running."""
    made = World(tmp_path, lane_template, host, monkeypatch, **options)
    try:
        made.start()
        yield made
    finally:
        left = made.stop()
    assert left == [], f"children left running after the test: {left}"


@pytest.fixture
def world(tmp_path, lane_template, host, monkeypatch):
    yield from serve(tmp_path, lane_template, host, monkeypatch)


@pytest.fixture
def landing_world(tmp_path, lane_template, host, monkeypatch):
    yield from serve(tmp_path, lane_template, host, monkeypatch, landing=True)


# (the parent's measures that only show the model what to hand back are not read by a condition: an advisory the bundle accepts)
pytestmark = pytest.mark.filterwarnings("ignore::loom.contracts.UnusedMeasureWarning")

FINDING = "the refusal of a stale session has no test"


def test_each_agent_keeps_its_own_session(world):
    """The parent's second cycle resumes the session its first began, and the worker it started, which hears a task and then a bounce,
    resumes its own: one conversation each in its own store, told only what is new, and the two never the same."""
    world.queue("model-parent", start_worker(), bounce(["the worker stopped"]))
    world.queue("model-worker", work(), work(findings=["the worker stopped"]))
    world.queue("harness-work", {"mode": "crash"}, {"edits": DEMO_EDITS, "reply": the_report()})

    world.cycle("one", polls=("github",))
    assert world.states() == {UNIT: "failed"}  # the first run died: the parent bounces it to its live worker
    world.cycle("two")
    assert world.states() == {UNIT: "reported"}

    by_role = {role: [c for c in world.calls("model") if c["role"] == role] for role in ("parent", "worker")}
    for role, calls in by_role.items():
        assert [c["resumed"] for c in calls] == [False, True], role  # the first call began a session, the second resumed it
        assert calls[0]["session"] == calls[1]["session"]
        assert "New since your last reply" in calls[1]["prompt"] and "Recent context" not in calls[1]["prompt"]  # and sent only what is new
    assert by_role["parent"][0]["session"] != by_role["worker"][0]["session"]  # two stores, two conversations
    assert "the worker stopped" not in by_role["worker"][0]["prompt"] and "the worker stopped" in by_role["worker"][1]["prompt"]

    for store, role in ((world.work_dir / ".loom" / "data" / "devloop-goal-2.sqlite3", "parent"),
                        (world.child_store("worker", WORKTREE) / "devloop-worker.sqlite3", "worker")):
        ledger = sqlite3.connect(f"file:{store}?mode=ro", uri=True)  # every exchange is in the store's own log, under its session
        named = ledger.execute("select \"gen_ai.conversation.id\" from audit_ledger where checkpoint_stage = 'inferred' order by id").fetchall()
        assert named == [(by_role[role][0]["session"],)] * 2, role


def test_two_workers_one_file_bounce(world):
    """Two units add the same file. The door publishes the first and refuses the second (it does not apply on the new tip): the verdict
    is `refused` with the door's words, the parent bounces it to its own live worker, whose branch is put on the goal's tip with its
    change on top (the conflict left as markers for the worker), and the next publish is accepted."""
    alpha, beta = "harness/2-alpha", "harness/2-beta"
    world.fake_pytest()  # what this case is about is the door and the bounce, not the tests of the two files

    def mine(name, line, body):
        edits = [["write", "src/shared.txt", body], ["write", f"src/{name}.py", "X = 1\n"], ["write", f"tests/test_{name}.py", "def test_it():\n    assert True\n"]]
        return {"edits": edits, "peek": ["src/shared.txt"], "reply": the_report(covers=[line], message=f"feat(#2): {name}\n\nWhy: {name}.\nRisk: a conflict.")}

    publish = proposal("publish", goal=2)
    world.queue("model-parent", together(start_worker(alpha, [CHECKLIST[0]]), start_worker(beta, [CHECKLIST[1]])), together(publish, publish))
    world.queue("model-worker", work(alpha, [CHECKLIST[0]]), work(beta, [CHECKLIST[1]]))
    world.queue("harness-work", mine("alpha", CHECKLIST[0], "alpha\n"), mine("beta", CHECKLIST[1], "beta\n"))

    world.cycle("one", polls=("github",))
    assert world.states() == {alpha: "reported", beta: "reported"}
    world.cycle("two")  # the oldest report first: alpha lands, beta does not apply on its tip
    verdicts = {row["fields"]["unit"]: row["fields"] for row in world.rows("type == 'verdict'")}
    assert verdicts[alpha]["state"] == "clean" and verdicts[alpha]["pushed"]
    refusal = verdicts[beta]
    assert refusal["state"] == "refused" and not refusal["pushed"] and "does not apply cleanly" in refusal["reason"]
    assert world.states() == {alpha: "clean", beta: "refused"} and world.goal_commits() == ["feat(#2): alpha"]
    assert world.lane.stub.boxes() == [True, False, False]  # the refused unit ticked nothing

    # the model hands the door's words to beta's worker; its resumed session finds the conflict on its branch and settles it
    world.queue("model-parent", bounce([refusal["reason"]], unit=beta, lines=[CHECKLIST[1]]), publish)
    world.queue("model-worker", work(beta, [CHECKLIST[1]], findings=[refusal["reason"]]))
    world.queue("harness-work", mine("beta", CHECKLIST[1], "alpha\nbeta\n"))
    world.cycle("three")
    prompt = [c["prompt"] for c in world.calls("model") if c["role"] == "parent"][-1]  # what the model read of the refusal, to copy it
    assert "m.reasons" in prompt and "does not apply cleanly" in prompt and f"'{beta}': ['{CHECKLIST[1]}']" in prompt
    first, second = [c for c in world.calls("harness") if c["cwd"].endswith("harness-2-beta")]
    assert second["resumed"] and second["session"] == first["session"] and refusal["reason"] in second["stdin"]
    assert "<<<<<<<" in second["peek"]["src/shared.txt"] and "alpha" in second["peek"]["src/shared.txt"]  # beta's change sat on alpha's tip, in conflict
    assert world.states() == {alpha: "clean", beta: "reported"}

    world.cycle("four")
    assert world.states() == {alpha: "clean", beta: "clean"} and world.goal_commits() == ["feat(#2): alpha", "feat(#2): beta"]
    assert world.lane.stub.boxes() == [True, True, False]


def children_of(world, alias):
    folder = world.work_dir / ".loom" / "data" / "children" / "devloop-goal-2" / alias
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def test_the_loop_from_line_to_held_pr(landing_world):
    """The loop's whole lifecycle in one world (a world is a parent with its children and a repository: it is dear), with the real publish door
    and, at the end, the real open and land doors in a temporary repository with a bare origin and the doors' `GH` stub (not real: GitHub
    itself, and the suite the land door runs, which is the doors' own runner stub that prints its CPU line).

    A worker runs Loom's plugin, its session events going to the parent's adapter. A second parent cycle that starts while it is mid-task (the
    stand-in is slower than the parent's wait for a child's first cycle) is offered nothing for that unit: no second worker, no review, no
    bounce. The door refuses the unit's header (the covering tests having run for real), and the same live worker is bounced; the publish is
    stored with the commit found by its `Unit:` trailer, and only that verdict lets a review in: a judge blind to the worker's words, in a
    scratch worktree that goes with it, and none while it is mid-judgement. The finding goes to the same worker, a second bounce to the same
    child, and the amended publish, which the door still reads as `review: needed`, leaves the unit fixed with no second review. The hold
    then opens at the land door's first refusal (the PR is open and not held) and holds at the second try. Nothing is merged, pushed or edited by hand."""
    world = landing_world
    release_work, release_review = world.standin / "release-work", world.standin / "release-review"
    publish, hold = proposal("publish", goal=2), proposal("hold", goal=2)
    world.queue("model-parent", start_worker(lines=CHECKLIST), together(start_worker(lines=CHECKLIST), review_request(), bounce([FINDING], lines=CHECKLIST)), publish)
    world.queue("model-worker", work(lines=CHECKLIST))
    world.queue("harness-work", {"wait_for": str(release_work), "edits": DEMO_EDITS, "reply": the_report(covers=CHECKLIST)})
    world.stub.outcome.write_text(outcome_text(refuse="the header says feat over a diff of docs"))

    # --- a worker mid-task: nothing is offered for its unit
    world.cycle("one", polls=("github",))  # (it returns after its wait for the child's first cycle, with the worker still at the task)
    assert world.states() == {UNIT: "working"} and [c["kind"] for c in world.calls("harness")] == ["work"]
    assert CHECKLIST[0] in world.calls("model")[0]["prompt"]  # the issue's open lines are in what the parent's model reads
    [call] = world.calls("harness")  # the worker's harness: Loom's plugin, its session events to the parent's adapter
    assert call["cwd"].endswith(f".claude/worktrees/{WORKTREE}") and not call["resumed"]
    assert {k: v for k, v in call["env"].items() if k in ("LOOM_URL", "LOOM_ADAPTER")} == {"LOOM_URL": world.url, "LOOM_ADAPTER": "events"}
    assert call["argv"][call["argv"].index("--plugin-dir") + 1].endswith("clients/claude-code")
    [claim] = [row["fields"] for row in world.rows("type == 'claim'")]
    assert (claim["lines"], claim["bounce"]) == (CHECKLIST, False)
    asked = world.proposals(world.cycle("two")["cycle_id"])
    assert [(a["method"], a["outcome"]) for a in asked] == [("start_worker", "handler_error"), ("review", "rejected"), ("bounce", "rejected")]
    assert children_of(world, "worker") == [WORKTREE] and children_of(world, "reviewer") == []  # one worker, no reviewer
    assert [c["kind"] for c in world.calls("harness")] == ["work"] and world.states() == {UNIT: "working"}  # and nothing ran twice
    release_work.write_text("")
    world.wait_for_state(UNIT, "reported")
    [report] = [row["fields"] for row in world.rows("type == 'report'")]
    assert report["paths"] == ["src/demo.py", "tests/test_demo.py"] and report["outside"] == [] and report["worktree"] == WORKTREE

    # --- the door refuses the header: bounce one, to the same live worker
    world.cycle("three")  # (the covering tests run for real here, once)
    world.fake_pytest()
    [refusal] = [row["fields"] for row in world.rows("type == 'verdict'")]
    assert refusal["state"] == "refused" and not refusal["pushed"] and "contradicts the diff" in refusal["reason"]
    world.stub.outcome.write_text(outcome_text(flags=["a referee file changed"], holds=[("b", "changes how we work")]))  # the door reads the unit again, and now asks for a review
    world.queue("model-parent", bounce([refusal["reason"]], lines=CHECKLIST), together(review_request(), publish), together(publish, review_request()),
                together(review_request(), publish), bounce([FINDING], lines=CHECKLIST), publish, review_request())
    world.queue("model-worker", work(lines=CHECKLIST, findings=[refusal["reason"]]), work(lines=CHECKLIST, findings=[FINDING]))
    world.queue("harness-work", {"edits": [["write", "src/demo.py", "VALUE = 2\n"]], "reply": the_report(covers=CHECKLIST)},
                {"edits": [["write", "src/demo.py", "VALUE = 3\n"]], "reply": the_report(covers=CHECKLIST)})
    world.queue("model-reviewer", proposal("judge"))
    world.queue("harness-review", {"wait_for": str(release_review), "peek": ["unit.diff"], "reply": verdict_of([FINDING])})
    world.cycle("four")
    assert world.states() == {UNIT: "reported"}
    asked = world.proposals(world.cycle("five")["cycle_id"])  # a review nobody's verdict calls for, then the publish
    assert [(a["method"], a["outcome"]) for a in asked] == [("review", "rejected"), ("publish", "success")]
    [verdict] = [row["fields"] for row in world.rows("type == 'verdict'") if row["fields"]["state"] == "needs_review"]
    assert (verdict["review"], verdict["reasons"]) == ("needed", ["a referee file changed"])
    assert verdict["questions"] == ["Hold b: it changes how we work."] and verdict["pushed"] and verdict["tied"]
    published = world.lane.remote(GOAL_BRANCH)
    assert verdict["sha"] == published and verdict["sha"].startswith(verdict["door_sha"])
    assert world.states() == {UNIT: "needs_review"} and world.lane.stub.boxes() == [True, True, True]
    world.stub.outcome.write_text(outcome_text(flags=["a referee file changed"]))  # (no hold of its own: the land door reads this too)

    # --- a reviewer mid-judgement: no second judge
    asked = world.proposals(world.cycle("six")["cycle_id"])  # (it returns with the reviewer still judging) nothing stands reported now, so no publish; the verdict calls the review
    assert [(a["method"], a["outcome"]) for a in asked] == [("publish", "rejected"), ("review", "success")]
    assert world.states() == {UNIT: "reviewing"} and [c["kind"] for c in world.calls("harness")] == ["work", "work", "review"]
    asked = world.proposals(world.cycle("seven")["cycle_id"])
    assert [(a["method"], a["outcome"]) for a in asked] == [("review", "rejected"), ("publish", "rejected")]
    assert len(children_of(world, "reviewer")) == 1 and [c["kind"] for c in world.calls("harness")] == ["work", "work", "review"]
    release_review.write_text("")
    world.wait_for_state(UNIT, "reviewed_findings")
    [review] = [row["fields"] for row in world.rows("type == 'review'")]
    assert (review["state"], review["findings"], review["sha"]) == ("reviewed_findings", [FINDING], verdict["sha"])
    [judged] = [c for c in world.calls("harness") if c["kind"] == "review"]  # the judge's session: a scratch worktree of the unit's tree, the diff (a file) and the reasons in hand
    assert judged["cwd"].endswith(f"review-{WORKTREE}") and "VALUE = 2" in judged["peek"]["unit.diff"] and "a referee file changed" in judged["stdin"]
    for worker_words in ("Why: the demo", "test_demo failed", verdict["sha"]):
        assert worker_words not in judged["stdin"] and worker_words not in judged["peek"]["unit.diff"]  # blind: nothing the worker said about its work
    assert not (world.work_dir / ".claude" / "worktrees" / f"review-{WORKTREE}").exists()  # and it goes with the call

    # --- the finding goes to the same worker, a second bounce: a new cycle there, the same session
    world.cycle("eight")
    prompt = next(c["prompt"] for c in reversed(world.calls("model")) if c["role"] == "parent")  # what the model read to write the bounce it was given
    assert f"m.findings = {{'{UNIT}': ['{FINDING}']}}" in prompt and f"'{UNIT}': {CHECKLIST!r}" in prompt  # the findings and the unit's lines
    assert world.states() == {UNIT: "reported"}
    world.cycle("nine")
    assert world.states() == {UNIT: "fixed"}  # the door says `needed` again; the unit was reviewed once
    amended = [row["fields"] for row in world.rows("type == 'verdict'")][0]
    assert (amended["review"], amended["reviewed"], amended["amended"], amended["tied"]) == ("needed", True, True, True)
    runs = [c for c in world.calls("harness") if c["kind"] == "work"]
    assert [c["resumed"] for c in runs] == [False, True, True] and len({c["session"] for c in runs}) == 1  # one session, resumed twice
    assert refusal["reason"] in runs[1]["stdin"] and FINDING in runs[2]["stdin"] and FINDING not in runs[1]["stdin"]
    stored = sqlite3.connect(f"file:{world.child_store('worker', WORKTREE) / 'devloop-worker.sqlite3'}?mode=ro", uri=True)
    assert stored.execute("select type from observations order by rowid").fetchall() == [("task",), ("bounce",), ("bounce",)]  # one child heard all three
    assert [r["fields"]["state"] for r in world.rows("type == 'review'")] == ["reviewed_findings"]  # one review, ever
    assert world.goal_commits() == ["feat(#2): a demo"]

    asked = world.proposals(world.cycle("ten", polls=("git", "suite"))["cycle_id"])  # no second review is offered, and no second judge ran
    assert [(a["method"], a["outcome"]) for a in asked] == [("review", "rejected")]
    assert [c["kind"] for c in world.calls("harness")] == ["work", "work", "review", "work"]
    # (the taps now show what the door made: the amended commit, by the trailer the verdict was found with, and the suite file)
    [commit] = [row["fields"] for row in world.rows(f"type == 'commit' && fields.sha == '{amended['sha']}'")]
    assert commit["trailers"]["Unit"] == [UNIT]
    [run] = [row["fields"] for row in world.rows("type == 'suite_run'")]
    assert (run["file"], run["tests"], run["failed"], run["errors"]) == (f"{WORKTREE}.xml", 1, 0, 0)

    # --- the hold, with the real open and land doors
    tip = world.lane.remote(GOAL_BRANCH)
    main_before = world.lane.remote("main")
    subprocess.run(["git", "-C", str(world.lane.origin), "update-ref", "refs/pull/1/head", tip], check=True)  # what GitHub makes of a PR
    stub = world.lane.stub
    stub.diff.write_text("src/demo.py\ntests/test_demo.py\n")
    stub.view.write_text(json.dumps({**GOOD_VIEW, "headRefOid": tip, "headRefName": GOAL_BRANCH, "commits": [{"oid": tip}], "mergeable": "UNKNOWN"}))
    world.queue("model-parent", hold, hold)
    asked = world.proposals(world.cycle("eleven", polls=("github",))["cycle_id"])
    assert [(a["method"], a["outcome"]) for a in asked] == [("hold", "pending")]  # the maintainer's decision waits for them
    before = len(stub.calls())

    def approve() -> dict:
        pending = httpx.get(f"{world.url}/proposals").json()
        return httpx.post(f"{world.url}/proposals/{pending[0]['proposal_id']}/approve", json={"actor": {"id": "maintainer", "kind": "human"}}, timeout=300).json()

    failed = approve()
    assert failed["outcome"] == "handler_error" and "PR #1 is open but the land door did not record it as held" in failed["errors"][0]
    verbs = [tuple(c[:2]) for c in stub.calls()[before:]]
    assert ("pr", "create") in verbs and ("pr", "edit") not in verbs  # the open door made the PR; the land door stopped before it wrote

    stub.view.write_text(json.dumps({**json.loads(stub.view.read_text()), "mergeable": "MERGEABLE"}))  # GitHub settled
    asked = world.proposals(world.cycle("twelve", polls=("github",))["cycle_id"])
    assert [(a["method"], a["outcome"]) for a in asked] == [("hold", "pending")]  # a PR open but not held is held, not left
    before = len(stub.calls())
    held = approve()
    assert held["outcome"] == "success" and held["result"]["pr"] == 1 and held["result"]["held"] is True

    calls = stub.calls()[before:]
    assert not {tuple(c[:2]) for c in calls} & {("pr", "merge"), ("pr", "close"), ("pr", "review"), ("label", "create"), ("issue", "edit")}
    [edit] = [c for c in calls if c[:2] == ["pr", "edit"]]
    assert edit[edit.index("--add-label") + 1] == HOLD_LABEL and "--merge" not in edit
    body = json.loads(stub.view.read_text())["body"]
    assert body.startswith("Refs #2") and "Closes" not in body and "Outcome: findings=1 bounces=2 mutation=none" in body
    assert "Merge goal #2's PR #1, squashed?" in body and "the maintainer merges it squashed" in body.lower()
    folded = world.lane.remote(GOAL_BRANCH)  # the open door's one push, with lease: the branch is one commit now, the units' tree under the goal's message
    assert world.lane.remote("main") == main_before and folded != tip and world.goal_commits() == [f"goal(#2): {GOAL_TITLE}"]
    read = lambda *a: subprocess.run(["git", *a], cwd=world.lane.origin, capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
    assert read("rev-parse", f"{folded}^{{tree}}") == read("rev-parse", f"{tip}^{{tree}}") and read("log", "-1", "--format=%(trailers:key=Unit,valueonly)", folded) == UNIT
    suite = [run for door in world.doors for run in door.suites]
    assert suite and "not tooling and not real_inference" in suite[0]["argv"]  # the land door ran the suite on main plus the goal branch
