"""The dev loop whole: the parent bundle served as the API server serves it, its worker and reviewer as the children the engine
starts inside it, a temporary repository with a bare origin (nothing is pushed to it: the loop commits and lands locally), the real unit
and landing doors over `GH` and `DANGER_BIN` stubs, the real GitHub tap over a loopback API in GitHub's shapes, and a stand-in `claude`
function for every model and harness call (`tests/devloop_support.py`).

What these prove is what only the whole proves; the handlers' own cases are in `tests/test_devloop_handlers.py`, the bundles'
in `tests/test_devloop_bundles.py`. Every wait is bounded, and the children a test starts are stopped with it, the ones the parent
detached too: a test fails if a child's lock is still held after it.
"""

from __future__ import annotations

import sqlite3

import httpx
import pytest

from .children_support import Host
from .devloop_support import (
    DEMO_EDITS, GOAL_TITLE, UNIT, WORKTREE, World, bounce, git, proposal, review_request, start_worker, the_report, together,
    units_verdict_of, work,
)
from .doors import CHECKLIST, lane_template_for, outcome_text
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
    """The parent's second cycle resumes the session its first began. A worker whose run died is bounced with its findings to a FRESH worker
    (a tag of its own): that child begins a session of its own, told the findings, and never resumes the first (ADR 0015 rule 2)."""
    fixer = f"{WORKTREE}-fix"
    world.queue("model-parent", start_worker(), bounce(["the worker stopped"], tag=fixer))
    world.queue("model-worker", work(), work(findings=["the worker stopped"]))
    world.queue("harness-work", {"mode": "crash"}, {"edits": DEMO_EDITS, "reply": the_report()})

    world.cycle("one", polls=("github",))
    assert world.states() == {UNIT: "failed"}  # the first run died: the parent bounces it, with the findings it has, to a fresh worker
    world.cycle("two")
    assert world.states() == {UNIT: "reported"}

    parent = [c for c in world.calls("model") if c["role"] == "parent"]
    assert [c["resumed"] for c in parent] == [False, True] and parent[0]["session"] == parent[1]["session"]  # the parent's conversation goes on
    assert "New since your last reply" in parent[1]["prompt"] and "Recent context" not in parent[1]["prompt"]  # and it sends only what is new
    workers = [c for c in world.calls("model") if c["role"] == "worker"]
    assert [c["resumed"] for c in workers] == [False, False] and workers[0]["session"] != workers[1]["session"]  # two children, two conversations
    assert "the worker stopped" not in workers[0]["prompt"] and "the worker stopped" in workers[1]["prompt"]

    stores = (
        (world.work_dir / ".loom" / "data" / "devloop-goal-2.sqlite3", parent[0]["session"], 2),
        (world.child_store("worker", WORKTREE) / "devloop-worker.sqlite3", workers[0]["session"], 1),
        (world.child_store("worker", fixer) / "devloop-worker.sqlite3", workers[1]["session"], 1),
    )
    for store, session, exchanges in stores:  # every exchange is in the store's own log, under its session
        ledger = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
        named = ledger.execute("select \"gen_ai.conversation.id\" from audit_ledger where checkpoint_stage = 'inferred' order by id").fetchall()
        assert named == [(session,)] * exchanges, store


def test_two_workers_one_file_bounce(world):
    """Two units add the same file. The door publishes the first and refuses the second (it does not apply on the new tip): the verdict
    is `refused` with the door's words, the parent bounces it to a fresh worker, whose branch is put on the goal's tip with its change on top
    (the conflict left as markers for it), and the next publish is accepted."""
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

    # the model hands the door's words to a fresh worker for beta; its branch is restacked onto the goal's tip, the conflict is its to settle
    world.queue("model-parent", bounce([refusal["reason"]], unit=beta, lines=[CHECKLIST[1]], tag="harness-beta-fix"), publish)
    world.queue("model-worker", work(beta, [CHECKLIST[1]], findings=[refusal["reason"]]))
    world.queue("harness-work", mine("beta", CHECKLIST[1], "alpha\nbeta\n"))
    world.cycle("three")
    prompt = [c["prompt"] for c in world.calls("model") if c["role"] == "parent"][-1]  # what the model read of the refusal, to copy it
    assert "m.reasons" in prompt and "does not apply cleanly" in prompt and f"'{beta}': ['{CHECKLIST[1]}']" in prompt
    first, second = [c for c in world.calls("harness") if c["cwd"].endswith("harness-2-beta")]
    assert not second["resumed"] and second["session"] != first["session"] and refusal["reason"] in second["stdin"]
    assert "<<<<<<<" in second["peek"]["src/shared.txt"] and "alpha" in second["peek"]["src/shared.txt"]  # beta's change sat on alpha's tip, in conflict
    assert world.states() == {alpha: "clean", beta: "reported"}

    world.cycle("four")
    assert world.states() == {alpha: "clean", beta: "clean"} and world.goal_commits() == ["feat(#2): alpha", "feat(#2): beta"]
    assert world.lane.stub.boxes() == [True, True, False]


def approve(world) -> dict:
    """The maintainer approves the one pending proposal at the parent's API: its token names the actor, so the body carries none."""
    pending = world.client.get("/proposals").json()
    return world.client.post(f"/proposals/{pending[0]['proposal_id']}/approve", timeout=300).json()


def children_of(world, alias):
    folder = world.work_dir / ".loom" / "data" / "children" / "devloop-goal-2" / alias
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def test_the_loop_from_line_to_landed_goal(landing_world):
    """The loop's whole lifecycle in one world (a world is a parent with its children and a repository: it is dear), with the real unit
    door and the real landing door in a temporary repository with a bare origin, and the doors' `GH` stub (GitHub itself is not real, nor the
    suite the landing runs: the doors' own runner stub, which prints its CPU line).

    A worker runs Loom's plugin, its session events going to the parent's adapter. A second parent cycle that starts while it is mid-task is
    offered nothing for that unit: no second worker, no review, no bounce. The door refuses the unit's header (the covering tests having run for
    real), and a fresh worker takes the refusal. The next publish is critical: the door names reasons, and no review runs for it on its own. When
    every line is done and every unit stands clean or critical, the goal's one review runs (a blind reviewer over the goal branch's tip, its
    scratch worktree going with the call), and nothing runs while it is mid-judgement. Its finding goes to a fresh fixer, whose publish stands
    critical with no second review. The hold lands the goal on local main, the landing door pushes nothing, and the parent records the landing."""
    world = landing_world
    release_work, release_review = world.standin / "release-work", world.standin / "release-review"
    publish, land = proposal("publish", goal=2), proposal("hold", goal=2)
    fix_one, fix_two = f"{WORKTREE}-fix1", f"{WORKTREE}-fix2"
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
    assert {k: v for k, v in call["env"].items() if k in ("LOOM_URL", "LOOM_ADAPTER", "LOOM_TOKEN")} == {"LOOM_URL": world.url, "LOOM_ADAPTER": "events", "LOOM_TOKEN": world.token}  # the session signs in too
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

    # --- the door refuses the header: a fresh worker takes the refusal
    world.cycle("three")  # (the covering tests run for real here, once)
    world.fake_pytest()
    [refusal] = [row["fields"] for row in world.rows("type == 'verdict'")]
    assert refusal["state"] == "refused" and not refusal["pushed"] and "contradicts the diff" in refusal["reason"]
    world.stub.outcome.write_text(outcome_text(flags=["a referee file changed"], holds=[("b", "changes how we work")]))  # the door reads the unit again: critical
    world.queue("model-parent", bounce([refusal["reason"]], lines=CHECKLIST, tag=fix_one), publish, review_request(), together(review_request(), publish),
                bounce([FINDING], lines=CHECKLIST, tag=fix_two), publish, land)
    world.queue("model-worker", work(lines=CHECKLIST, findings=[refusal["reason"]]), work(lines=CHECKLIST, findings=[FINDING]))
    world.queue("harness-work", {"edits": [["write", "src/demo.py", "VALUE = 2\n"]], "reply": the_report(covers=CHECKLIST)},
                {"edits": [["write", "src/demo.py", "VALUE = 3\n"]], "reply": the_report(covers=CHECKLIST)})
    world.queue("model-reviewer", proposal("judge"))
    world.queue("harness-review", {"wait_for": str(release_review), "peek": [f"{WORKTREE}.diff"], "reply": units_verdict_of({UNIT: [FINDING]})})
    world.cycle("four")  # the fresh worker's run, bounced by the parent
    assert world.states() == {UNIT: "reported"}
    world.cycle("five")  # the fixer's commit is published: critical, the door names the reasons
    [verdict] = [row["fields"] for row in world.rows("type == 'verdict'") if row["fields"]["state"] == "critical"]
    assert verdict["reasons"] == ["a referee file changed"] and verdict["questions"] == ["Hold b: it changes how we work."]
    assert verdict["pushed"] and verdict["tied"] and world.lane.stub.boxes() == [True, True, True]
    assert world.states() == {UNIT: "critical"} and world.rows("type == 'review'") == []  # and no review runs for it on its own

    # --- every line is done and the unit stands critical: the goal's one review, and no second judge while it runs
    world.cycle("six", polls=("github",))  # (it returns with the reviewer still judging)
    assert world.states() == {UNIT: "reviewing"} and [c["kind"] for c in world.calls("harness")] == ["work", "work", "review"]
    asked = world.proposals(world.cycle("seven")["cycle_id"])
    assert [(a["method"], a["outcome"]) for a in asked] == [("review", "rejected"), ("publish", "rejected")]
    assert len(children_of(world, "reviewer")) == 1 and [c["kind"] for c in world.calls("harness")] == ["work", "work", "review"]
    release_review.write_text("")
    world.wait_for_state(UNIT, "reviewed_findings")
    [review] = [row["fields"] for row in world.rows("type == 'review'")]
    assert (review["state"], review["findings"], review["sha"]) == ("reviewed_findings", [FINDING], verdict["sha"])
    [judged] = [c for c in world.calls("harness") if c["kind"] == "review"]  # the judge's session: a scratch worktree of the goal's tip, the diff (a file) and the reasons in hand
    assert judged["cwd"].endswith("review-2") and "VALUE = 2" in judged["peek"][f"{WORKTREE}.diff"] and "a referee file changed" in judged["stdin"]
    for worker_words in ("Why: the demo", "test_demo failed", verdict["sha"]):
        assert worker_words not in judged["stdin"] and worker_words not in judged["peek"][f"{WORKTREE}.diff"]  # blind: nothing the worker said about its work
    assert not (world.work_dir / ".claude" / "worktrees" / "review-2").exists()  # and it goes with the call

    # --- the finding goes to a fresh fixer, whose publish stands critical with no second review
    world.cycle("eight")
    prompt = next(c["prompt"] for c in reversed(world.calls("model")) if c["role"] == "parent")  # what the model read to write the bounce it was given
    assert f"m.findings = {{'{UNIT}': ['{FINDING}']}}" in prompt and f"'{UNIT}': {CHECKLIST!r}" in prompt  # the findings and the unit's lines
    assert world.states() == {UNIT: "reported"}
    world.cycle("nine")
    assert world.states() == {UNIT: "critical"}
    amended = [row["fields"] for row in world.rows("type == 'verdict'")][0]
    assert (amended["amended"], amended["tied"], amended["state"]) == (True, True, "critical")
    runs = [c for c in world.calls("harness") if c["kind"] == "work"]
    assert [c["resumed"] for c in runs] == [False, False, False] and len({c["session"] for c in runs}) == 3  # three fresh workers
    assert refusal["reason"] in runs[1]["stdin"] and FINDING in runs[2]["stdin"] and FINDING not in runs[1]["stdin"]
    assert [r["fields"]["state"] for r in world.rows("type == 'review'")] == ["reviewed_findings"]  # one review, ever

    # --- the hold: the landing door lands the goal on local main, and pushes nothing
    main_before = world.lane.remote("main")
    asked = world.proposals(world.cycle("ten", polls=("github",))["cycle_id"])
    assert [(a["method"], a["outcome"]) for a in asked] == [("hold", "pending")]  # the maintainer's decision waits for them
    approved = approve(world)
    assert approved["outcome"] == "success", approved.get("errors")
    assert approved["result"]["goal"] == 2 and approved["result"]["landed"] is True
    sha = approved["result"]["sha"]
    assert git(world.work_dir, "rev-parse", "main").strip().startswith(sha) and world.lane.remote("main") == main_before  # local main moved, origin did not
    assert git(world.work_dir, "log", "-1", "--format=%s", "main").strip() == f"goal(#2): {GOAL_TITLE}"
    [landing] = [row["fields"] for row in world.rows("type == 'landing'")]
    assert (landing["goal"], landing["sha"]) == (2, sha)  # the parent's record of the landing
    assert [run for door in world.doors for run in door.suites] and "not tooling and not real_inference" in world.doors[-1].suites[0]["argv"]  # the landing door ran the suite
