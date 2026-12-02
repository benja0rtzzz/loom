"""The native harness (`loom.harness.native`): a bundle's own model and capabilities as a harness, over real git and a real store.

A scripted model (the `ChatTransport` seam) or a provider's wire (`HttpChatTransport` over `httpx.MockTransport`) answers; the
bundle's capabilities run for real, the covering-tests one included, behind stand-ins (a sandbox that applies nothing, a `uv` whose
pytest reports one passing test). The one `real_inference` test reaches a remote OpenAI-compatible service, the provider and the model
named by the environment (`LOOM_REAL_PROVIDER`, `LOOM_REAL_MODEL`) and never by this file; it is skipped, with its reason, where they or the
provider's `<PROVIDER>_API_KEY` are not in it. The driver's own cases are `tests/test_core_run.py`'s.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from loom.contracts import ApprovalMode, Capability, InferenceConfig, Principal, PrincipalKind, RiskTier
from loom.harness import HarnessRun, HarnessRunFailed, HarnessUnavailable, NativeHarness
from loom.core import run as run_module
from loom.harness.native import TASK
from loom.inference.http import HttpChatTransport
from loom.inference.types import TransportError
from loom.storage import SqliteStorageBackend
from loom.tools import NotAWorktree
from loom_devloop import sandbox

from .support import copy_tree, make_bundle
from .test_core_run import CAPS, INBOX, PUT, Mute, Script, call, reply
from .test_devloop_native import SANDBOX, executable, git
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

RUN_TESTS = Capability(
    method="run_tests", risk=RiskTier.mutating, approval=ApprovalMode.auto, workspace=True, handler="loom_devloop.native:run_tests",
    params_schema={"type": "object", "properties": {}, "additionalProperties": False},
)
GREEN = {"green": {"aggregation": "latest", "field": "fields.result.passed", "filter": "type == 'action' && fields.method == 'run_tests' && fields.outcome == 'success'", "default": 0}}
JAMS = {"jams": {"aggregation": "count", "filter": "type == 'action' && fields.method == 'jam' && fields.outcome == 'success'", "default": 0}}
GREEN_PYTEST = (  # a `uv` whose pytest reports one passing test: the real pytest is tests/test_devloop_native.py's
    '#!/bin/sh\nfor a; do case "$a" in --junitxml=*) xml="${a#--junitxml=}" ;; esac; done\n'
    'printf \'<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"/></testsuites>\' > "$xml"\n'
)
GATED = Capability(  # lets one actor in
    method="gated", risk=RiskTier.mutating, approval=ApprovalMode.auto, workspace=False, handler="tests.test_core_run:plain",
    condition="actor.id == 'worker-7'", params_schema={"type": "object", "additionalProperties": False},
)
GATES = {"gates": {"aggregation": "count", "filter": "type == 'action' && fields.method == 'gated' && fields.outcome == 'success'", "default": 0}}
PUTS = {"puts": {"aggregation": "count", "filter": "type == 'action' && fields.method == 'put' && fields.outcome == 'success'", "default": 0}}
DEMO = [call("put", path="src/demo.py", text="VALUE = 1\n"), call("put", path="tests/test_demo.py", text="def test_demo():\n    assert True\n")]


def jam(*, workspace: Path) -> dict:
    """Leave the worktree's index locked, as a git run by another process would."""
    (workspace / ".git" / "index.lock").write_text("")
    return {"jammed": True}


def worker(name: str = "native-test", *, goal: str = "m.puts >= 2", measures: dict | None = None, capabilities=None, adapters=None, **more):
    caps = [PUT, RUN_TESTS, Capability(method="jam", risk=RiskTier.mutating, approval=ApprovalMode.auto, workspace=True,
                                       handler="tests.test_harness_native:jam", params_schema={"type": "object", "additionalProperties": False}),
            GATED, *CAPS[1:]]
    return make_bundle(name, objectives={"goal": goal}, measures=measures or PUTS, adapters=adapters or [INBOX], capabilities=capabilities or caps, **more)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = tmp_path_factory.mktemp("native-harness-template")
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    (root / ".gitignore").write_text("__pycache__/\n")
    (root / "a.txt").write_text("one\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


@dataclass
class Rig:
    wt: Path
    sessions: Path
    bin: Path

    def harness(self, bundle, transport, **more) -> NativeHarness:
        return NativeHarness(bundle, store=self.sessions, transport=transport, **more)

    def job(self, task: str = "do the task", session: str | None = None) -> HarnessRun:
        return HarnessRun(task=task, workspace=self.wt, session=session)

    def store_of(self, session: str) -> Path:
        return self.sessions / session


@pytest.fixture
def rig(tmp_path, monkeypatch, template):
    wt, bin = tmp_path / "wt", tmp_path / "bin"
    copy_tree(template, wt)
    bin.mkdir()
    executable(bin / "sandbox-standin", SANDBOX.format(log=tmp_path / "sandbox.log"))
    executable(bin / "uv", GREEN_PYTEST)
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(sandbox, "PREFIX", (str(bin / "sandbox-standin"), "-p"))
    monkeypatch.setattr(sandbox, "CHECK", ("/usr/bin/true",))
    return Rig(wt, tmp_path / "sessions", bin)


def audit_methods(bundle, store: Path) -> list[str]:
    """The methods of the actions the ledger shows executed, oldest first."""
    with SqliteStorageBackend(bundle, base_dir=store) as storage:
        rows = storage.query_audit()
        proposed = {r.proposal_id: r.model_output["method"] for r in rows if r.model_output}
        return [proposed[r.proposal_id] for r in rows if r.checkpoint_stage.value == "executed"]


async def test_a_task_becomes_a_tested_change(rig):
    bundle = worker(goal="m.green == 1", measures=GREEN)
    model = Script(reply(*DEMO), reply(call("run_tests")))
    before = git(rig.wt, "rev-parse", "HEAD")
    got = await rig.harness(bundle, model).run(rig.job("write the demo and its test"))

    assert "write the demo and its test" in model.calls[0][-1].content and f"'kind': '{TASK}'" in model.calls[0][-1].content  # the task is the first observation
    assert sorted(git(rig.wt, "diff", "--cached", "--name-only").split()) == ["src/demo.py", "tests/test_demo.py"]
    assert "+VALUE = 1" in got.change and "+def test_demo" in got.change and "__pycache__" not in got.change
    assert git(rig.wt, "rev-parse", "HEAD") == before and git(rig.wt, "remote").strip() == ""  # staged, never committed or pushed
    assert audit_methods(bundle, rig.store_of(got.session)) == ["put", "put", "run_tests"]  # every edit and test run is in the audit log
    assert json.loads(got.message) == {"recommendation": "go", "rationale": "r"}  # the message is what the model concluded
    assert (got.usage.tokens.prompt_tokens, got.usage.tokens.completion_tokens, got.usage.tokens.total_tokens) == (None, None, 30)  # the aggregate is one total
    assert got.usage.report == {"calls": 2, "cycles": 3}


async def test_a_session_continues_after_a_limit(rig):
    """The provider's 429 ends the first drive, its session kept; the next call resumes the store and finishes the unit."""
    bundle = worker()
    sent = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            body = {"choices": [{"message": {"content": reply(call("put", path="one.txt", text="1"))}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
            return httpx.Response(200, json=body)
        return httpx.Response(429, text='{"error": {"message": "rate limit exceeded"}}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        limited = HttpChatTransport(endpoint="https://provider.example/v1", model="m", api_key="sk-secret", http_client=client)
        with pytest.raises(HarnessRunFailed, match="usage limit") as raised:
            await rig.harness(bundle, limited).run(rig.job("first task"))
    session = raised.value.session
    assert session and rig.store_of(session).is_dir() and "sk-secret" not in str(raised.value)
    assert (rig.wt / "one.txt").read_text() == "1"

    model = Script(reply(call("put", path="two.txt", text="2")))
    got = await rig.harness(bundle, model).run(rig.job("second task", session=session))
    assert got.session == session and sorted(git(rig.wt, "diff", "--cached", "--name-only").split()) == ["one.txt", "two.txt"]
    prompt = model.calls[0][-1].content
    assert "second task" in prompt and "'path': 'one.txt'" in prompt  # the store's memory carried over, with the new task on top
    assert got.usage.tokens.total_tokens == 15  # this drive's calls only


async def test_a_loop_fails_with_its_session(rig):
    with pytest.raises(HarnessRunFailed, match="stopped, stalled: 2 cycles in a row") as raised:
        await rig.harness(worker(), Script(reply(call("where"))), stall=2).run(rig.job())
    assert rig.store_of(raised.value.session).is_dir()


async def test_the_bundle_s_breaker_fails_it(rig):
    bundle = worker(limits={"max_calls": 1, "window": "1d"})
    with pytest.raises(HarnessRunFailed, match="stopped, limits: max_calls reached") as raised:
        await rig.harness(bundle, Script(reply(call("where")))).run(rig.job())
    assert raised.value.session


@pytest.mark.parametrize("status, body, expected", [
    (401, '{"error": "invalid key"}', "native run failed: TransportError"),  # a revoked key is no limit
    (500, "upstream down", "native run failed: TransportError"),
    (200, "<html>gateway</html>", "malformed chat-completions response"),
])
async def test_a_failing_provider_is_a_failed_run(rig, status, body, expected):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status, text=body))) as client:
        model = HttpChatTransport(endpoint="https://provider.example/v1", model="m", api_key="sk-secret", http_client=client)
        with pytest.raises(HarnessRunFailed, match=expected) as raised:
            await rig.harness(worker(), model).run(rig.job())
    assert "usage limit" not in str(raised.value) and "sk-secret" not in str(raised.value) and raised.value.session


async def test_a_git_failure_keeps_the_session(rig):
    with pytest.raises(HarnessRunFailed, match="reading its change from git failed") as raised:
        await rig.harness(worker(goal="m.jams >= 1", measures=JAMS), Script(reply(call("jam")))).run(rig.job())
    assert rig.store_of(raised.value.session).is_dir()  # the drive happened: a resume finds it


async def test_a_standing_goal_costs_no_call(rig):
    model = Script(reply())
    got = await rig.harness(worker(goal="1 == 1"), model).run(rig.job())
    assert (got.change, got.usage, got.message, len(model.calls)) == ("", None, "every active objective passes", 0)


@pytest.mark.parametrize("session, why", [
    ("../elsewhere", "is not a native session"),
    ("native-short", "is not a native session"),
    ("native-" + "0" * 32, "cannot be resumed"),
])
async def test_a_session_must_be_ours_and_there(rig, session, why):
    with pytest.raises(HarnessRunFailed, match=why):
        await rig.harness(worker(), Script(reply())).run(rig.job(session=session))
    assert not rig.sessions.exists()


async def test_a_non_worktree_is_refused(rig, tmp_path):
    with pytest.raises(NotAWorktree):
        await rig.harness(worker(), Script(reply())).run(HarnessRun(task="t", workspace=tmp_path))


class Dead(Script):
    async def probe(self) -> None:
        raise TransportError("no route to the provider")


def two_push() -> dict:
    return {**INBOX, "name": "second"}


@pytest.mark.parametrize("build, why", [
    (lambda: (make_bundle("p1"), {}), "has 0 push adapters"),
    (lambda: (make_bundle("p2", adapters=[INBOX, two_push()]), {}), "has 2 push adapters"),
    (lambda: (make_bundle("p3", adapters=[INBOX]), {"adapter": "nowhere"}), "not a `trigger: push` adapter"),
    (lambda: (make_bundle("p4", adapters=[INBOX], storage={"backend": "sqlite", "options": {"path": "own.sqlite3"}}), {}), "its own store path"),
])
async def test_an_unfit_bundle_is_unavailable(tmp_path, build, why):
    bundle, more = build()
    with pytest.raises(HarnessUnavailable, match=why):
        await NativeHarness(bundle, store=tmp_path, transport=Script(reply()), **more).probe()


async def test_an_unreachable_model_is_unavailable(tmp_path, monkeypatch):
    # The load refuses a provider with no endpoint and no default for its name; the harness still words one that slips past it.
    unbuildable = make_bundle("p5", adapters=[INBOX]).model_copy(update={"inference": InferenceConfig.model_construct(provider="acme", model="m")})
    with pytest.raises(HarnessUnavailable, match="cannot be reached"):
        await NativeHarness(unbuildable, store=tmp_path).probe()
    with pytest.raises(HarnessUnavailable, match="failed its probe: no route"):
        await NativeHarness(worker(), store=tmp_path, transport=Dead(reply())).probe()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(HarnessUnavailable, match="git not found"):
        await NativeHarness(worker(), store=tmp_path, transport=Script(reply())).probe()


async def test_a_fit_bundle_probes_clean(tmp_path):
    await NativeHarness(worker(), store=tmp_path, transport=Script(reply())).probe()
    await NativeHarness(make_bundle("two", adapters=[INBOX, two_push()]), store=tmp_path, adapter="second", transport=Script(reply())).probe()


@pytest.mark.parametrize("path", ["src/loom/core/run.py", "src/loom/harness/native.py"])
def test_no_import_of_the_loop(path):
    tree = ast.parse((Path(__file__).resolve().parent.parent / path).read_text())
    named = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)] + [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [m for m in named if m.split(".")[0] == "loom_devloop"]


# --- what a run is given, and what it is held to ----------------------------------------------------------------------------------

async def test_a_named_adapter_gets_the_task(rig):
    bundle = worker(adapters=[INBOX, two_push()])
    with pytest.raises(HarnessUnavailable, match="has 2 push adapters"):
        await rig.harness(bundle, Script(reply())).run(rig.job())  # (two to choose from, and no name)
    model = Script(reply(*DEMO))
    got = await rig.harness(bundle, model, adapter="second").run(rig.job("send it to the second"))
    assert "send it to the second" in model.calls[0][-1].content
    with SqliteStorageBackend(bundle, base_dir=rig.store_of(got.session)) as storage:
        rows = storage.query_observations(select=["source", "type"], limit=50).rows
    assert {row["source"] for row in rows if row["type"] == TASK} == {"second"}  # and to no other


async def test_the_actor_given_is_the_gate_s(rig):
    bundle = worker(goal="m.gates >= 1", measures=GATES)
    got = await rig.harness(bundle, Script(reply(call("gated"))), actor=Principal(id="worker-7", kind=PrincipalKind.service)).run(rig.job())
    assert audit_methods(bundle, rig.store_of(got.session)) == ["gated"]
    with pytest.raises(HarnessRunFailed, match="stopped, cycles") as raised:  # the driver's own name for its actor is not let in
        await rig.harness(bundle, Script(reply(call("gated"))), max_cycles=1).run(rig.job())
    assert audit_methods(bundle, rig.store_of(raised.value.session)) == []


async def test_the_cycle_bound_is_the_drive_s(rig):
    model = Script(*(reply(call("put", path=f"{n}", text="t")) for n in range(9)))
    with pytest.raises(HarnessRunFailed, match="stopped, cycles: 2 cycles were turned") as raised:
        await rig.harness(worker(goal="m.puts >= 99"), model, max_cycles=2).run(rig.job())
    assert len(model.calls) == 2 and raised.value.session


async def test_a_store_in_the_workspace_is_refused(rig):
    """The ledger would be staged with the change."""
    harness = NativeHarness(worker(), store=rig.wt / ".sessions", transport=Script(reply(*DEMO)))
    with pytest.raises(HarnessRunFailed, match="inside the workspace") as raised:
        await harness.run(rig.job())
    assert raised.value.session is None and not (rig.wt / ".sessions").exists()
    assert git(rig.wt, "status", "--porcelain") == ""


@pytest.mark.parametrize("spoil", ["file", "garbage"])
async def test_a_store_not_made_fails_the_run(rig, monkeypatch, spoil):
    closed = []

    class Built(Script):
        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(run_module, "build_transport", lambda inference, **_: Built(reply()))  # (the harness is given none: the drive builds it)
    bundle = worker()
    if spoil == "file":
        rig.sessions.write_text("not a folder")
    else:
        folder = rig.sessions / ("native-" + "0" * 32)
        folder.mkdir(parents=True)
        (folder / f"{bundle.name}.sqlite3").write_bytes(b"this is not a database" * 100)
    session = None if spoil == "file" else "native-" + "0" * 32
    with pytest.raises(HarnessRunFailed, match="store cannot be made") as raised:  # never an OSError, nor a sqlite3 error
        await NativeHarness(bundle, store=rig.sessions).run(rig.job(session=session))
    assert closed == [True]  # and the model the drive built is closed


@pytest.mark.parametrize("wording", [
    "monthly usage limit hit", "daily limit reached", "rate limit exceeded", "rate-limited", "ratelimit", "out of quota", "Too Many Requests",
])
async def test_each_limit_wording_is_a_limit(rig, wording):
    """What a CLI transport passes on of its CLI's words: each of the harness's patterns on its own."""
    with pytest.raises(HarnessRunFailed, match="hit a usage limit") as raised:
        await rig.harness(worker(), Script(TransportError(wording))).run(rig.job())
    assert raised.value.session and rig.store_of(raised.value.session).is_dir()


@pytest.mark.parametrize("body", ["upstream busy", ""])
async def test_a_429_is_a_limit_any_body(rig, body):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(429, text=body))) as client:
        model = HttpChatTransport(endpoint="https://provider.example/v1", model="m", api_key="sk-secret", http_client=client)
        with pytest.raises(HarnessRunFailed, match="hit a usage limit") as raised:
            await rig.harness(worker(), model).run(rig.job())
    assert raised.value.session and "sk-secret" not in str(raised.value)


async def test_no_reported_count_reports_none(rig):
    got = await rig.harness(worker(), Mute(reply(*DEMO))).run(rig.job())
    assert (got.usage.tokens.prompt_tokens, got.usage.tokens.completion_tokens, got.usage.tokens.total_tokens) == (None, None, None)
    assert got.usage.report == {"calls": 1, "cycles": 2}  # the calls are Loom's own count


# --- the one real model -------------------------------------------------------------------------------------------------------------

PROVIDER = os.environ.get("LOOM_REAL_PROVIDER", "")
MODEL = os.environ.get("LOOM_REAL_MODEL", "")


@pytest.mark.real_inference
@pytest.mark.skipif(
    not (PROVIDER and MODEL and os.environ.get(f"{PROVIDER.upper()}_API_KEY")),
    reason="real native-harness test: needs LOOM_REAL_PROVIDER and LOOM_REAL_MODEL (a remote OpenAI-compatible service) and that "
           "provider's <PROVIDER>_API_KEY in the environment; select with -m real_inference",
)
async def test_a_real_model_stages_a_change(rig):
    """The bundle's `inference` block alone names the service: the harness code is the one the scripted tests ran."""
    bundle = worker(
        "native-real", goal="m.puts >= 1", directive=(
            "You are a coding worker. Read the newest `task` observation and do it with your capabilities. Propose `put` once with the "
            "exact path and text the task gives, then propose nothing."),
        inference={"provider": PROVIDER, "model": MODEL, "structured_output": "prompt_fallback"},
    )
    harness = NativeHarness(bundle, store=rig.sessions)
    await harness.probe()
    got = await harness.run(rig.job("Create the file hello.txt containing exactly: hello"))
    assert "hello.txt" in got.change and "+hello" in got.change and got.session
    assert audit_methods(bundle, rig.store_of(got.session)) == ["put"]
    assert got.usage is not None and got.usage.tokens.total_tokens
