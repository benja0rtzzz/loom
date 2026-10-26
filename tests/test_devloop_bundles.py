"""The dev loop's three bundles (`tests/bundles/bundle.devloop*.yaml`) as configuration, and the gate they put in front of every capability.

The parent governs one goal by the module routine; a worker and a reviewer sit beside it as its children. Here: they load and dry-spawn
within the raised budget, what the rules of goal 2 say of them holds (approvals, no capability that merges or pushes, no path but a tap's argv,
the same names in the bundle and in the handlers), the goal's objective is counted from a real-shaped issue record through the real GitHub tap
and parks the agent once reached, and each capability runs only where the parent's own log says it may, because its condition reads a measure
and never the model's word. The processes are in `tests/test_devloop_e2e.py`.
"""

from __future__ import annotations

import ast
import os
import runpy
import subprocess
import tomllib
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from loom.config import load_bundle
from loom.contracts import ApprovalMode, RiskTier, SessionMode
from loom.core.__main__ import _build_adapters
from loom.core.compose import compose_child
from loom.audit import CheckpointStage, LedgerOutcome
from loom.secrets import FileSecretBackend
from loom_devloop import proc, publish, records

from .claude_code_support import PLUGIN, event
from .devloop_support import BUNDLES, PARENT, ROOT, UNIT, GitHub, Loop, QUIET, install_standins, lines_body, proposal, review_request, start_worker

from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .test_handler_import_boundary import _scan
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

# The measures that show the model what to hand back (`unit_lines`, `findings`, `reasons`) are read in its prompt, not by a condition.
pytestmark = pytest.mark.filterwarnings("ignore::loom.contracts.UnusedMeasureWarning")

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
WORKER, REVIEWER = BUNDLES / "bundle.devloop-worker.yaml", BUNDLES / "bundle.devloop-reviewer.yaml"


def config(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def lines_of(path: Path) -> int:
    return len(path.read_text().splitlines())


# --- they load, within the budget -----------------------------------------------------------------------------------------------


def test_the_three_load_and_dry_spawn():
    bundle = load_bundle(PARENT)  # dry-spawns both children, to the depth it allows
    assert bundle.name == "devloop-goal-2" and set(bundle.agents.children) == {"worker", "reviewer"}
    composed = {alias: compose_child(alias, ref, BUNDLES) for alias, ref in bundle.agents.children.items()}
    assert {alias: c.bundle.name for alias, c in composed.items()} == {"worker": "devloop-worker", "reviewer": "devloop-reviewer"}
    assert [c.method for c in composed["worker"].bundle.capabilities] == ["work"]
    assert [c.method for c in composed["reviewer"].bundle.capabilities] == ["judge"]
    persistent = {alias: ref.persistence.value for alias, ref in bundle.agents.children.items()}
    assert persistent == {"worker": "persistent", "reviewer": "ephemeral"}  # a worker is reached again under its tag; a review is once


def test_they_fit_the_raised_budget():
    kind = tomllib.loads((ROOT / "kinds.toml").read_text())["kind"]["bundle"]
    mine = [PARENT, WORKER, REVIEWER]
    assert kind["total"] == 1579 and all(lines_of(p) <= kind["per_file"] for p in mine)
    assert sum(lines_of(p) for p in BUNDLES.glob("*.yaml")) <= kind["total"]


@pytest.mark.parametrize("path", [PARENT, WORKER, REVIEWER], ids=lambda p: p.stem)
def test_each_reasons_through_the_claude_cli(path):
    inference = load_bundle(path, check_children=False).inference
    assert inference.provider == "claude-cli" and inference.endpoint is None  # keyless, real inference
    assert inference.model == ("sonnet" if path == PARENT else "haiku")


@pytest.mark.parametrize("path", [PARENT, WORKER, REVIEWER], ids=lambda p: p.stem)
def test_each_keeps_its_session(path):
    assert load_bundle(path, check_children=False).inference.session is SessionMode.keep  # one conversation across its cycles


# --- the rules of goal 2 -------------------------------------------------------------------------------------------------------------------------


def test_the_maintainers_decision_is_human():
    caps = {c.method: c for c in load_bundle(PARENT).capabilities}
    assert set(caps) == {"start_worker", "publish", "review", "bounce", "hold"}
    assert (caps["hold"].risk, caps["hold"].approval) == (RiskTier.dangerous, ApprovalMode.human)
    assert not [c.method for c in caps.values() if c.risk is RiskTier.dangerous and c.approval is ApprovalMode.auto]
    assert {m for m, c in caps.items() if c.approval is ApprovalMode.human} == {"hold"}  # nothing else waits on the maintainer
    for path in (WORKER, REVIEWER):
        assert all(c.risk is not RiskTier.dangerous for c in load_bundle(path, check_children=False).capabilities)


def test_handlers_are_the_ones_named():
    handlers = {c.method: c.handler for c in load_bundle(PARENT).capabilities}
    assert handlers == {
        "start_worker": "loom.tools.children:spawn_child", "publish": "loom_devloop.publish:publish",
        "review": "loom.tools.children:spawn_child", "bounce": "loom.tools.children:spawn_child", "hold": "loom_devloop.hold:hold",
    }
    assert config(WORKER)["capabilities"][0]["handler"] == "loom_devloop.worker:work"
    assert config(REVIEWER)["capabilities"][0]["handler"] == "loom_devloop.reviewer:judge"
    assert config(PARENT)["capabilities"][1]["params_schema"]["properties"] == {"goal": {"const": 2}}  # the goal is named in the bundle


_FORBIDDEN = {"merge", "approve", "--merge", "--squash", "--rebase", "--admin", "--delete-branch", "label"}
#: Every git subcommand the package runs. `push` is not among them: the loop reaches origin through the publish door alone.
_GIT = {"fetch", "for-each-ref", "rev-parse", "worktree", "symbolic-ref", "status", "add", "apply", "reset", "diff", "show", "merge-base", "log",
     "archive", "init", "commit", "-c"}  # the reviewer's scratch: a one-commit repository of the goal tip, made in the package


def _calls(tree):
    """(git subcommands, constants other than docstrings) of a module: `proc.git(sub, ...)` and `proc.run(["git", sub, ...])`."""
    docstrings = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                  and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    subs, consts = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            consts.add(node.value)
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "proc"):
            continue
        first = node.args[0] if node.args else None
        if node.func.attr == "git" and isinstance(first, ast.Constant):
            subs.add(first.value)
        if node.func.attr == "run" and isinstance(first, ast.List) and len(first.elts) > 1 and isinstance(first.elts[0], ast.Constant) and first.elts[0].value == "git":
            subs.add(first.elts[1].value)
    return subs, consts


def test_the_package_never_merges_or_pushes():
    """The rules' Never, as a scan of what the package can run: only these git subcommands (no push), no string that is a merge, an approval or
    a label, and the two doors are the only scripts it starts."""
    subs, consts = set(), set()
    for source in sorted((ROOT / "src" / "loom_devloop").glob("*.py")):
        found = _calls(ast.parse(source.read_text()))
        subs |= found[0]
        consts |= found[1]
    assert subs and subs <= _GIT
    assert not _FORBIDDEN & consts and not [c for c in consts if "tracker" in c]  # nor the tracker door: a goal body is edited by no handler
    assert {c for c in consts if c.endswith(".sh")} == {proc.OPEN_DOOR, proc.LAND_DOOR}


def _strings(node, under=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, (*under, key))
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item, under)
    elif isinstance(node, str):
        yield under, node


def test_no_path_but_a_taps_argv():
    """The checkout is the directory Loom is started in; a path in a bundle would point a handler anywhere. Only an adapter's
    `options.command` (the argv its tap needs) holds one, and only relative to that directory."""
    for path in (PARENT, WORKER, REVIEWER):
        for under, text in _strings(config(path)):
            if under[:1] == ("behavior",) or "command" in under or under[-1:] in (("pattern",), ("bundle",), ("secret_ref",), ("condition",), ("filter",), ("handler",)):
                continue
            assert "/" not in text and "\\" not in text, f"{path.name}: {'.'.join(under)} = {text!r}"
    argv = [a for adapter in config(PARENT)["adapters"] if "options" in adapter for a in adapter["options"]["command"]]
    assert not [a for a in argv if a.startswith(("/", "~", ".."))]  # nothing absolute, nothing that leaves the checkout


def test_bundle_and_handlers_agree():
    adapters = {a["name"]: a for a in config(PARENT)["adapters"]}
    assert [name for name, a in adapters.items() if a["trigger"]["mode"] == "push"] == [records.EVENTS]  # one push adapter takes it all
    assert adapters["git"]["options"]["command"] == publish.GIT_TAP  # the tap publish runs again to find the commit
    assert adapters["suite"]["options"]["command"][-1] == str(publish.RESULTS)  # the folder publish writes its JUnit files in
    assert all(set(a["trigger"]) == {"mode"} for a in adapters.values())  # no adapter cadence: goal.evaluate_every alone sets it
    assert adapters["github"]["auth"]["type"] == "api_token" and adapters["github"]["auth"]["secret_ref"].startswith("vault://")
    for path in (WORKER, REVIEWER):  # each child takes a task on exactly one push adapter
        assert [a["trigger"]["mode"] for a in config(path)["adapters"]] == ["push"]


def test_the_wheel_ships_the_handlers(tmp_path):
    """A bundle's handler string must import from an installed wheel, not only from this tree: build the wheel and look for every module
    the three bundles name (the handlers live outside src/loom, so a packages line that forgets them ships a loop that cannot start)."""
    built = subprocess.run(["uv", "build", "--offline", "--wheel", "--out-dir", str(tmp_path), str(ROOT)], capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    [wheel] = tmp_path.glob("*.whl")
    shipped = set(zipfile.ZipFile(wheel).namelist())
    modules = {c["handler"].split(":")[0] for path in (PARENT, WORKER, REVIEWER) for c in config(path)["capabilities"]}
    assert {m for m in modules if m.startswith("loom_devloop.")} == {"loom_devloop.publish", "loom_devloop.hold", "loom_devloop.worker", "loom_devloop.reviewer"}
    assert [m for m in sorted(modules) if f"{m.replace('.', '/')}.py" not in shipped] == []
    assert {f"loom_devloop/{m}.py" for m in ("proc", "log", "records", "sandbox")} <= shipped  # and what they import

def test_the_handlers_import_no_storage():
    assert _scan(ROOT / "src" / "loom_devloop") == []  # ADR 0008 §1: a handler gets Loom's data through its API, never its store


# --- the objective: open lines reach zero, then the agent parks ----------------------------------------------------------------------


@pytest.fixture
def github():
    holder = {"ticked": 1}
    api = GitHub(lambda: lines_body(holder["ticked"]))
    api.holder = holder
    yield api
    api.close()


async def test_zero_open_lines_park_the_agent(tmp_path, monkeypatch, github):
    """The goal's open Checklist lines are counted by the real GitHub tap from a real-shaped issue; each terminal objective is met
    only after it has held for a stretch, the agent is then served and reasons no more, a box unticked again does not wake it, and a new
    bundle revision does."""
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    install_standins(tmp_path / "bin", github.url)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    FileSecretBackend().put("vault://devloop/github-read", '{"token": "t0k3n"}')
    loop = Loop(tmp_path / "store")
    tap = [a for a in _build_adapters(loop.bundle) if a.config.name == "github"]  # (the git and suite taps are the e2e's: each is a process)
    wiring = dict(adapters=tap, secrets=FileSecretBackend())

    async def turn(minutes: int, *, reply=QUIET, poll: bool = True):  # (a turn after which nothing changed on GitHub need not poll it: the tap is a process)
        result = await loop.cycle(reply, at=T0 + minutes * MINUTE, **{**wiring, "adapters": tap if poll else []})
        status = {s.objective: s.lifecycle.value for s in loop.storage.list_status()}
        return result, status

    first, status = await turn(0)  # two lines open: the tap counted them from the issue body
    assert loop.measures(T0)["open_lines"] == 2 and first.reasoned and status == {"lines_done": "active", "landed": "active"}

    github.holder["ticked"] = 3
    second, status = await turn(1)  # zero open: the objective passes, but one passing cycle resolves nothing
    assert loop.measures(T0)["open_lines"] == 0 and status["lines_done"] == "active" and not second.served
    _, status = await turn(7, poll=False)  # held across the window: met. The goal has not landed yet, so the agent is not served and still reasons
    assert status == {"lines_done": "met", "landed": "active"}

    loop.put("events", records.landing(3, "9f8e7d6"))  # another goal's landing: not this objective
    await turn(8)
    still, status = await turn(14, poll=False)
    assert status == {"lines_done": "met", "landed": "active"} and not still.served and loop.measures(T0)["landed"] == 0

    loop.put("events", records.landing(2, "1a2b3c4"))  # the landing door moved local main to the goal's commit: landed
    await turn(15)
    last, status = await turn(21, poll=False)
    assert status == {"lines_done": "met", "landed": "met"} and last.served and not last.reasoned

    github.holder["ticked"] = 2  # a box unticked again: the reading fails, the retired objective stays retired
    woke, status = await turn(40)
    assert loop.measures(T0)["open_lines"] == 1 and woke.served and not woke.reasoned and status["lines_done"] == "met"

    before = loop.bundle.revision
    loop.revise("A new revision of the same bundle.")  # reopening a goal is a new revision, never a box
    assert loop.bundle.revision != before
    reopened, status = await turn(50, poll=False)
    assert reopened.reasoned and not reopened.served and status["lines_done"] == "active"  # the retired objective is live again
    loop.close()


# --- every capability runs only where the parent's log says it may ----------------------------------------------------------------------


@pytest.fixture
def loop(tmp_path):
    made = Loop(tmp_path)
    yield made
    made.close()


async def test_the_parent_resumes_its_session(loop):
    """The bundle keeps a session (its model is a coding agent): the parent's second cycle resumes the one its first began, and the
    new bundle revision after that begins another."""
    loop.issue(ticked=1)  # lines open: the objective fails and the cycle reasons
    asked = []
    for minutes in (0, 1):
        await loop.cycle(QUIET, at=T0 + minutes * MINUTE)
        asked.append(loop.transport.sessions[0])
    assert asked[0].id is None and asked[1].id == loop.storage.kept_session().id is not None

    loop.revise("A new revision of the same bundle.")
    await loop.cycle(QUIET, at=T0 + 2 * MINUTE)
    assert loop.transport.sessions[0].id is None and loop.storage.kept_session().id != asked[1].id


def standing(loop: Loop, *states: str) -> None:
    """A unit per state, each at that state: its newest record."""
    for n, state in enumerate(states):
        kind = {"reported": records.REPORT, "outside": records.REPORT, "failed": records.REPORT, "limit": records.REPORT,
                "working": records.CLAIM, "reviewing": records.CLAIM,
                "critical": records.VERDICT, "clean": records.VERDICT, "refused": records.VERDICT}.get(state, records.REVIEW)
        loop.push(kind, f"harness/2-unit{n}", state)


# What the log holds (a unit per state), then what each capability is told: auto runs, human waits for a person, deny refuses.
@pytest.mark.parametrize("states, wanted", [
    (["reported"], {"publish": "auto", "review": "deny", "bounce": "deny"}),
    (["clean"], {"publish": "deny", "review": "deny", "bounce": "deny"}),
    (["critical"], {"publish": "deny", "review": "auto", "bounce": "deny"}),  # the goal's one review, once every line is done
    (["reviewed_clean"], {"publish": "deny", "review": "deny", "bounce": "deny"}),
    (["reviewed_findings"], {"publish": "deny", "review": "deny", "bounce": "auto"}),  # the findings go to a fresh fixer
    (["refused"], {"publish": "deny", "review": "deny", "bounce": "auto"}),
    (["outside"], {"publish": "deny", "review": "deny", "bounce": "auto"}),
    (["failed"], {"publish": "deny", "review": "deny", "bounce": "auto"}),
    (["limit"], {"publish": "deny", "review": "deny", "bounce": "auto"}),  # a usage limit mid-wave: nothing is published
    (["clean", "critical"], {"publish": "deny", "review": "auto", "bounce": "deny"}),
    (["reviewed_clean", "reported", "refused"], {"publish": "auto", "review": "deny", "bounce": "auto"}),
    (["working"], {"publish": "deny", "review": "deny", "bounce": "deny"}),  # work in flight is offered nothing: no second hand, no second judge
    (["reviewing"], {"publish": "deny", "review": "deny", "bounce": "deny"}),
    (["critical", "reviewed_clean"], {"publish": "deny", "review": "deny", "bounce": "deny"}),  # reviewed once: no second review, even of a critical unit
    (["working", "critical"], {"publish": "deny", "review": "deny", "bounce": "deny"}),  # a unit in flight holds the review back
    (["reviewing", "refused"], {"publish": "deny", "review": "deny", "bounce": "auto"}),
], ids=lambda value: "+".join(value) if isinstance(value, list) and isinstance(value[0], str) else "")
def test_a_unit_stands_and_the_gate_follows(loop, states, wanted):
    loop.issue(ticked=3)  # every line done: the goal's end, where its one review is asked
    standing(loop, *states)
    assert {method: loop.decision(method).value for method in wanted} == wanted


@pytest.mark.parametrize("states, held", [
    ([], "human"),  # (nothing known of any unit: the lines are all ticked)
    (["clean"], "human"), (["reviewed_clean", "critical"], "human"),  # a critical unit is closed once the goal's review has run
    (["critical"], "deny"),  # a critical unit no review has read yet
    (["reported"], "deny"), (["refused"], "deny"), (["reviewed_findings"], "deny"), (["failed"], "deny"),
    (["outside"], "deny"), (["limit"], "deny"), (["working"], "deny"), (["reviewing"], "deny"),
    (["clean", "critical", "reviewed_findings"], "deny"),  # one unit that is not closed holds the whole goal back
], ids=lambda value: "+".join(value) if isinstance(value, list) else str(value) or "none")
def test_hold_needs_every_unit_closed(loop, states, held):
    """Module-routine Open: the goal lands once every line is ticked AND every unit closed. The door ticks a line at publish, so
    the lines can be done while a unit still waits for the goal's review or its fix."""
    loop.issue(ticked=3)
    standing(loop, *states)
    assert loop.decision("hold").value == held


def test_a_usage_limit_waits_for_its_reset(loop):
    """A unit that hit a usage limit is bounced after the limit lifts: its wait record is counted only until then (a window over a
    record stamped a window before the reset), and only for that unit."""
    loop.issue(ticked=1)
    now = datetime.now(timezone.utc)
    standing(loop, "limit")
    assert loop.decision("bounce") is ApprovalMode.auto  # (no reset was told: nothing to wait for)

    loop.put("events", records.wait("harness/2-unit0", now + timedelta(hours=2)))
    assert loop.measures()["waiting"] == {"harness/2-unit0": 1} and loop.decision("bounce") is ApprovalMode.deny
    standing_other = loop.push(records.REPORT, "harness/2-other", records.REFUSED)
    assert loop.decision("bounce") is ApprovalMode.auto and standing_other  # another unit's refusal is a bounce of its own
    assert loop.measures(now + timedelta(hours=3))["waiting"] == {}  # and three hours on, the limit has lifted
    far = records.wait("harness/2-far", now + timedelta(days=30))
    loop.put("events", far)
    assert loop.measures()["waiting"]["harness/2-far"] == 1  # a reset beyond the window waits from now: never forgotten, never early


def test_a_lifted_limit_is_bounced(loop):
    loop.issue(ticked=1)
    standing(loop, "limit")
    loop.put("events", records.wait("harness/2-unit0", datetime.now(timezone.utc) - timedelta(minutes=5)))  # told, and passed
    assert loop.measures()["waiting"] == {} and loop.decision("bounce") is ApprovalMode.auto


def test_a_cold_start_asks_a_human(loop):
    assert loop.measures()["unit_state"] == {}  # an empty log reads empty, not as a unit that stands anywhere
    assert {m: loop.decision(m).value for m in ("publish", "bounce")} == {"publish": "deny", "bounce": "deny"}
    # no issue seen: the lines' state is an absent signal, so the three that read it wait for a person (review: no unit is critical yet)
    assert loop.decision("start_worker") is ApprovalMode.human and loop.decision("hold") is ApprovalMode.human
    assert loop.decision("review") is ApprovalMode.human


def test_a_worker_starts_only_for_open_lines(loop):
    loop.issue(ticked=1)
    assert loop.decision("start_worker") is ApprovalMode.auto
    loop.issue(ticked=3)
    assert loop.decision("start_worker") is ApprovalMode.deny


@pytest.mark.parametrize("change, held", [
    (lambda loop: None, "human"),
    (lambda loop: loop.push(records.VERDICT, UNIT, records.CRITICAL), "deny"),  # a critical unit no review has read
    (lambda loop: loop.suite("harness-2-demo.xml", failed=1), "deny"),  # a red covering run
    (lambda loop: loop.issue(ticked=2), "deny"),  # a line still open
], ids=["ready", "critical-unreviewed", "suite-red", "line-open"])
def test_hold_waits_or_is_refused(loop, change, held):
    loop.issue(ticked=3)
    change(loop)
    assert loop.decision("hold").value == held


async def test_an_uncalled_review_is_refused(loop):
    """The model proposes the goal's review while no unit stands critical: the condition refuses it and no reviewer is started. Once a unit
    stands critical, with every line done, the same proposal reaches the engine, once."""
    loop.issue(ticked=3)
    loop.push(records.VERDICT, UNIT, records.CLEAN)
    result = await loop.cycle(review_request(), at=T0)
    [execution] = result.executions
    assert execution.outcome is LedgerOutcome.rejected and "evaluated false" in execution.errors[0]
    assert loop.runner.launches == []

    loop.push(records.VERDICT, "harness/2-other", records.CRITICAL, reasons=["a referee file changed"])  # another unit stands critical
    result = await loop.cycle(review_request(), at=T0 + MINUTE)
    assert [launch.alias for launch in loop.runner.launches] == ["reviewer"]  # now the same proposal reaches the engine
    assert result.executions[0].outcome is not LedgerOutcome.rejected
    loop.push(records.REVIEW, "harness/2-other", records.REVIEWED_CLEAN)  # the review has run: it is never asked again
    assert loop.decision("review") is ApprovalMode.deny


async def test_the_hold_waits_for_the_maintainer(loop):
    loop.issue(ticked=3)
    result = await loop.cycle(proposal("hold", goal=2), at=T0)
    [execution] = result.executions
    assert execution.outcome is LedgerOutcome.pending and loop.runner.launches == []  # parked for a person; nothing ran


@pytest.mark.parametrize("reply, method", [
    (proposal("hold", goal=3), "hold"), (proposal("publish", goal=3), "publish"), (start_worker(unit="harness/3-demo"), "start_worker"),
], ids=["hold", "publish", "start"])
async def test_the_model_cannot_name_a_second_goal(loop, reply, method):
    """The goal is a constant of each capability's schema: a proposal for another is refused as the model's reply is checked (the model
    is asked again, and the cycle parks errored), and never reaches the gate, let alone a handler."""
    loop.issue(ticked=3 if method == "hold" else 1)
    result = await loop.cycle(reply, reply, reply, at=T0)  # the first try and the two it is given again
    assert result.executions == [] and loop.runner.launches == []
    assert result.emission_errors and all(f"(method '{method}')" in error for error in result.emission_errors)


async def test_a_landed_goal_leaves_nothing_to_ask(loop):
    """The landing door moved local main to the goal's commit: both objectives pass, and the model is not so much as asked."""
    loop.issue(ticked=3)
    loop.put("events", records.landing(2, "1a2b3c4"))
    result = await loop.cycle(proposal("hold", goal=2), at=T0)
    assert not result.reasoned and result.executions == [] and loop.transport.calls == []
    assert loop.measures(T0)["landed"] == 1


def test_a_landed_goal_offered_on_publish(loop):
    """Once the goal has landed, hold is offered again only when a unit has published since (a fix after a failed demo), not before."""
    loop.issue(ticked=3)
    standing(loop, "clean")
    loop.put("events", records.landing(2, "1a2b3c4"))
    assert loop.decision("hold") is ApprovalMode.deny
    loop.push(records.VERDICT, "harness/2-fix", records.CLEAN)
    assert loop.decision("hold") is ApprovalMode.human


def test_session_events_land_beside(loop):
    """The plugin's hooks post to the parent's one push adapter: a session's events are stored by kind, once each (a tool use has its own
    id), and no unit stands anywhere for them."""
    hook = runpy.run_path(str(PLUGIN / "hooks" / "loom_hook.py"))["record"]
    posted = [hook(event("SessionStart", "s1", source="startup")), hook(event("PostToolUse", "s1", tool_name="Bash", tool_use_id="t1")),
              hook(event("PostToolUse", "s1", tool_name="Bash", tool_use_id="t1")), hook(event("Stop", "s1", prompt_id="p1"))]
    for item in posted:
        loop.put("events", item)
    rows = loop.storage.query_observations(select=["type", "fields.tool"], limit=50).rows
    assert sorted(row["type"] for row in rows) == ["session_start", "stop", "tool_use"]  # the resent tool use was kept once
    assert [row["fields.tool"] for row in rows if row["type"] == "tool_use"] == ["Bash"]
    assert loop.measures()["unit_state"] == {}


async def test_every_action_is_an_audit_row(loop, tmp_path, monkeypatch):
    """A spawn, a publish, a review, a bounce and a hold each leave their rows in the ledger, from the proposal to however it ended
    (refused by a condition, waiting for a human, or run), whatever the gate decided."""
    monkeypatch.chdir(tmp_path)  # (no checkout here: the publish handler that runs says so, and touches nothing)
    monkeypatch.delenv("LOOM_URL", raising=False)
    loop.issue(ticked=1)
    loop.push(records.REPORT, UNIT, records.REPORTED)  # (so that publish and bounce are asked of a unit that stands)
    bounce_it = proposal("bounce", child="worker", tag="harness-2-demo", task=[{
        "kind": "bounce", "unit": UNIT, "lane": "harness", "goal": 2, "worktree": "harness-2-demo", "lines": ["a line"], "findings": []}])
    asked = {"start_worker": start_worker(), "publish": proposal("publish", goal=2), "review": review_request(), "bounce": bounce_it,
             "hold": proposal("hold", goal=2)}
    ended = {}
    for n, (method, reply) in enumerate(asked.items()):
        result = await loop.cycle(reply, at=T0 + n * MINUTE)
        [execution] = result.executions
        ended[method] = execution
    loop.issue(ticked=3)
    loop.push(records.VERDICT, UNIT, records.CLEAN)  # (the unit is closed now: the goal lands when every unit is)
    result = await loop.cycle(proposal("hold", goal=2), at=T0 + 9 * MINUTE)
    [ended["hold, lines done"]] = result.executions

    assert {m: e.outcome.value for m, e in ended.items()} == {
        "start_worker": "handler_error", "publish": "handler_error", "review": "rejected",
        "bounce": "rejected", "hold": "rejected", "hold, lines done": "pending"}
    for method, execution in ended.items():
        rows = loop.storage.query_audit(proposal_id=execution.proposal_id)
        assert rows and rows[0].checkpoint_stage is CheckpointStage.proposed and rows[0].model_output["method"] == method.split(",")[0]
        assert rows[-1].outcome is execution.outcome and rows[-1].cycle_id is not None
