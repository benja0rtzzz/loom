"""The driver (`loom.core.run`): a bundle's cycles turned until its goal stands or it must stop, over a scripted model.

Each test drives a real bundle (real store, registry, gate, executor, observations) with replies scripted through the
`ChatTransport` seam; `HttpChatTransport` over `httpx.MockTransport` stands in for a provider that errors, times out or is
revoked.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from loom.audit.ledger import CheckpointStage, LedgerOutcome
from loom.contracts import ActionProposal, ApprovalMode, Capability, Objective, Principal, PrincipalKind, RiskTier
from loom.core import run as run_module
from loom.core.run import ACTION, DriveRefused, Spent, Stop, drive
from loom.inference.http import HttpChatTransport
from loom.inference.transport import ChatTransport
from loom.inference.types import Completion, TokenUsage, TransportError
from loom.memory.policies import assemble as assemble_memory
from loom.safety.executor import ExecutionResult
from loom.storage import AuditWindowUsage, ObjectiveLifecycle, ObjectiveStatus, SqliteStorageBackend, StatusRecord
from loom.storage.records import TerminalState

from .support import make_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

INBOX = {"name": "inbox", "trigger": {"mode": "push"}, "normalize": {"mode": "passthrough", "type_from": "$.kind"}}
STAMP = datetime(2026, 1, 1, tzinfo=timezone.utc)


def put(*, path: str, text: str, workspace: Path) -> dict:
    target = workspace / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return {"path": path, "bytes": len(text)}


def where(*, workspace: Path) -> dict:
    return {"workspace": str(workspace)}


def big(*, workspace: Path, shape: str = "text") -> dict:
    return {"blob": "x" * 200_000} if shape == "text" else {"rows": ["ab"] * 20_000}


def bigs(*, workspace: Path) -> dict:
    return {"a": "a" * 5000, "b": "b" * 4000, "c": "c" * 3000}


def tick(*, workspace: Path) -> dict:
    """The same call, a new answer each time."""
    counter = workspace / "ticks"
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    return {"tick": count}


def same(*, workspace: Path, n: int = 0) -> dict:
    return {"same": True}


def boom(*, workspace: Path) -> dict:
    raise RuntimeError("disk on fire")


def plain() -> dict:
    return {"fine": True}


def cap(method: str, handler: str, *, properties: dict | None = None, approval=ApprovalMode.auto, workspace: bool = True) -> Capability:
    props = properties or {}
    return Capability(
        method=method, risk=RiskTier.mutating, approval=approval, workspace=workspace, handler=f"tests.test_core_run:{handler}",
        params_schema={"type": "object", "properties": props, "required": list(props), "additionalProperties": False},
    )


PUT = cap("put", "put", properties={"path": {"type": "string"}, "text": {"type": "string"}})
SHAPE = {"shape": {"type": "string"}}
CAPS = [PUT, cap("where", "where"), cap("big", "big", properties=SHAPE), cap("boom", "boom"), cap("plain", "plain", workspace=False),
        cap("held", "where", approval=ApprovalMode.human), cap("bigs", "bigs"), cap("tick", "tick"), cap("again", "where"),
        cap("same", "same", properties={"n": {"type": "integer"}})]


def bundle(*, goal: str = "m.puts >= 1", **fields):
    measures = {"puts": {"aggregation": "count", "filter": "type == 'action' && fields.method == 'put' && fields.outcome == 'success'", "default": 0}}
    fields = {"measures": measures, "adapters": [INBOX], "capabilities": CAPS, **fields}
    return make_bundle("drive-test", objectives=fields.pop("objectives", {"stored": goal}), **fields)


def call(method: str, **params) -> dict:
    return {"method": method, "params": params, "rationale": "r"}


def reply(*calls: dict) -> str:
    return json.dumps({"proposals": list(calls), "output": {"recommendation": "go", "rationale": "r"}})


class Script(ChatTransport):
    """Replies in order (the last one again once they run out; an exception is raised), each call kept."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        said = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(said, Exception):
            raise said
        return Completion(text=said, usage=TokenUsage(prompt_tokens=10, completion_tokens=5))


@pytest.fixture
def folders(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    return tmp_path / "store", work


def seen(b, store) -> list[dict]:
    """The action records the drive handed the bundle, oldest first."""
    with SqliteStorageBackend(b, base_dir=store) as storage:
        page = storage.query_observations(select=["fields"], limit=200, filter="type == 'action'")
        return list(reversed([row["fields"] for row in page.rows]))


async def go(b, folders, transport, **kw):
    store, work = folders
    return await drive(b, store=store, workspace=work, adapter="inbox", transport=transport, **kw)


async def test_the_goal_is_met_after_its_action(folders):
    model = Script(reply(call("put", path="a.txt", text="hi")))
    driven = await go(bundle(), folders, model)
    assert (driven.stop, driven.cycles, len(model.calls), driven.reached) == (Stop.met, 2, 1, True)
    assert (folders[1] / "a.txt").read_text() == "hi" and driven.output == {"recommendation": "go", "rationale": "r"}
    assert (driven.spent.calls, driven.spent.tokens) == (1, 15)  # the call's 10 prompt and 5 completion tokens, as the store's aggregate adds them


async def test_the_wiring_is_built_once(folders, monkeypatch):
    """A capability bound to a tool server starts it when the registry is built: once for the drive, never once per cycle."""
    from loom.core import __main__ as core_main
    from loom.core import run as run_module

    built = {"wiring": 0, "executor": 0}
    real_wiring, real_executor = core_main.build_wiring, run_module.Executor

    def counting_wiring(*args, **kwargs):
        built["wiring"] += 1
        return real_wiring(*args, **kwargs)

    def counting_executor(*args, **kwargs):
        built["executor"] += 1
        return real_executor(*args, **kwargs)

    monkeypatch.setattr(core_main, "build_wiring", counting_wiring)
    monkeypatch.setattr(run_module, "Executor", counting_executor)
    model = Script(reply(call("where")), reply(call("plain")), reply(call("put", path="a", text="b")))
    driven = await go(bundle(), folders, model)
    assert driven.stop is Stop.met and driven.cycles == 4 and len(model.calls) == 3  # four cycles, one registry, one executor
    assert built == {"wiring": 1, "executor": 1}


async def test_workspace_goes_to_every_capability(folders):
    model = Script(reply(call("where"), call("put", path="b.txt", text="x"), call("plain")))
    b = bundle()
    await go(b, folders, model)
    by_method = {r["method"]: r for r in seen(b, folders[0])}
    assert by_method["where"]["result"] == {"workspace": str(folders[1].resolve())}  # the folder given, for a capability Loom made no folder for
    assert (folders[1] / "b.txt").exists() and by_method["plain"]["outcome"] == "success"
    assert not (folders[0] / "workspaces").exists()  # and not the store's own workspace folders


async def test_every_outcome_is_an_observation(folders):
    model = Script(reply(call("put", path="a.txt", text="x" * 500), call("boom"), call("held"), call("where")))
    b = bundle()
    await go(b, folders, model)
    one = {r["method"]: r for r in seen(b, folders[0])}
    assert one["put"]["kind"] == ACTION and one["put"]["outcome"] == "success" and one["put"]["result"] == {"path": "a.txt", "bytes": 500}
    assert one["put"]["params"]["text"].startswith("x" * 80) and "more chars" in one["put"]["params"]["text"]  # a param in brief
    assert one["boom"]["outcome"] == "handler_error" and "disk on fire" in one["boom"]["error"] and "result" not in one["boom"]
    assert one["held"]["outcome"] == "pending"  # parked for a human: the model is told it did not run
    assert len({r["proposal"] for r in one.values()}) == 4  # each its own record, tied to its ledger rows


@pytest.mark.parametrize("shape", ["text", "rows"])
async def test_a_large_result_cannot_blank_memory(folders, shape):
    acted = {"acted": {"aggregation": "count", "filter": "type == 'action' && fields.outcome == 'success'", "default": 0}}
    b = bundle(goal="m.acted >= 1", measures=acted, memory={"policy": "tiered", "token_budget": 1000})
    driven = await go(b, folders, Script(reply(call("big", shape=shape))))
    assert driven.stop is Stop.met
    with SqliteStorageBackend(b, base_dir=folders[0]) as storage:
        lines = assemble_memory(b, storage) or []  # the newest line is the large one: over the budget it would be the whole window's end
    assert len(lines) == 1 and "'big'" in lines[0] and "'success'" in lines[0] and len(lines[0]) // 4 <= 250


async def test_a_loop_without_progress_stops(folders):
    model = Script(reply(call("where")))
    driven = await go(bundle(), folders, model, stall=3)
    assert (driven.stop, driven.cycles, len(model.calls)) == (Stop.stalled, 4, 4)  # the first call is new, the next three are not
    assert "3 cycles in a row" in driven.reason and "where" in driven.reason and not driven.reached


async def test_a_new_call_is_progress(folders):
    model = Script(reply(call("where")), reply(call("where"), call("plain")), reply(call("where")), reply(call("put", path="a", text="b")))
    driven = await go(bundle(), folders, model, stall=2)
    assert driven.stop is Stop.met and len(model.calls) == 4  # a repeated call between new ones is one idle cycle, under the bound of two


async def test_a_silent_model_stalls(folders):
    driven = await go(bundle(), folders, Script(reply()), stall=2)
    assert driven.stop is Stop.stalled and "proposed nothing" in driven.reason


async def test_unusable_replies_stall(folders):
    model = Script("this is not json")
    driven = await go(bundle(), folders, model, stall=2)
    assert driven.stop is Stop.stalled and "no reply of the model validated" in driven.reason and driven.output is None


async def test_the_limits_breaker_stops_it(folders):
    model = Script(reply(call("where")))
    driven = await go(bundle(limits={"max_calls": 1, "window": "1d"}), folders, model)
    assert driven.stop is Stop.limits and len(model.calls) == 1 and driven.reason.startswith("max_calls reached")


async def test_a_cycle_that_raises_ends_it(folders):
    failure = TransportError("the model is gone")
    driven = await go(bundle(), folders, Script(failure))
    assert driven.stop is Stop.errored and driven.error is failure and driven.reason == "TransportError: the model is gone"
    assert any(folders[0].glob("*.sqlite3"))  # the store stays, for a resume


async def test_cycles_are_bounded(folders):
    model = Script(*(reply(call("where"), call("put", path=f"{n}", text=f"t{n}")) for n in range(9)), reply())
    driven = await go(bundle(goal="m.puts >= 99"), folders, model, max_cycles=3, stall=9)
    assert (driven.stop, driven.cycles) == (Stop.cycles, 3)


async def test_a_served_agent_stops_unasked(folders):
    b = bundle(objectives={"stored": Objective(condition="m.puts >= 1", terminal=True)})
    with SqliteStorageBackend(b, base_dir=folders[0]) as storage:
        pins = TerminalState(condition="m.puts >= 1", resolved_revision=b.revision)
        storage.write_status(StatusRecord(objective="stored", status=ObjectiveStatus.passed, lifecycle=ObjectiveLifecycle.met,
                                          evaluated_at=STAMP, activated_at=STAMP, terminal=pins))
    model = Script(reply(call("where")))
    driven = await go(b, folders, model)
    assert (driven.stop, driven.cycles, len(model.calls), driven.reached) == (Stop.served, 1, 0, True)


async def test_a_measure_without_data_stops_it(folders):
    b = bundle(measures={"puts": {"aggregation": "latest", "field": "fields.nothing", "filter": "type == 'none'"}}, goal="m.puts >= 1")
    model = Script(reply(call("where")))
    driven = await go(b, folders, model)
    assert driven.stop is Stop.stalled and "no data" in driven.reason and not model.calls


async def test_a_second_drive_continues_the_store(folders):
    b = bundle()
    first = await go(b, folders, Script(reply(call("where")), reply(call("where")), reply(call("where"))), stall=1)
    assert first.stop is Stop.stalled
    model = Script(reply(call("put", path="a", text="b")))
    store, work = folders
    second = await drive(b, store=store, workspace=work, adapter="inbox", transport=model,
                         records=[{"kind": "task", "task": "go on", "at": "second"}])
    assert second.stop is Stop.met and [r["method"] for r in seen(b, store)] == ["where", "where", "put"]
    prompt = model.calls[0][-1].content
    assert "go on" in prompt and "'where'" in prompt  # the second drive's model reads what the first left
    assert second.spent.calls == 1  # and is charged for its own calls only


@pytest.mark.parametrize("change, why", [
    ({"adapter": "elsewhere"}, "not a `trigger: push` adapter"),
    ({"stall": 0}, "at least 1"),
    ({"max_cycles": 0}, "at least 1"),
])
async def test_an_unfit_call_is_refused(folders, change, why):
    store, work = folders
    kw = {"store": store, "workspace": work, "adapter": "inbox", "transport": Script(reply()), **change}
    with pytest.raises(DriveRefused, match=why):
        await drive(bundle(), **kw)
    assert not store.exists()  # refused before anything was made


async def test_an_own_store_path_is_refused(folders, tmp_path):
    b = bundle(storage={"backend": "sqlite", "options": {"path": str(tmp_path / "own.sqlite3")}})
    with pytest.raises(DriveRefused, match="its own store path"):
        await go(b, folders, Script(reply()))


async def test_a_refused_record_is_loud(folders):
    store, work = folders
    with pytest.raises(DriveRefused, match="refused 1 of 1"):
        await drive(bundle(), store=store, workspace=work, adapter="inbox", transport=Script(reply()), records=[{"no": "kind"}])


@pytest.mark.parametrize("status, body, error, says", [
    (429, '{"error": "usage limit"}', None, "returned 429"),  # a limit
    (401, '{"error": "invalid key"}', None, "returned 401"),  # a revoked credential
    (500, "upstream down", None, "returned 500"),  # an error
    (200, '{"no": "choices"}', None, "malformed chat-completions response"),  # malformed output (no choices, no error)
    (None, "", httpx.ReadTimeout("timed out"), "timed out"),  # a timeout
], ids=["limit", "revoked", "error", "malformed", "timeout"])
async def test_a_provider_that_fails_ends_it(folders, status, body, error, says):
    def serve(request: httpx.Request) -> httpx.Response:
        if error is not None:
            raise error
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        model = HttpChatTransport(endpoint="https://provider.example/v1", model="m", api_key="sk-secret", http_client=client)
        driven = await go(bundle(), folders, model)
    assert driven.stop is Stop.errored and says in driven.reason and isinstance(driven.error, TransportError)
    assert "sk-secret" not in driven.reason and driven.spent.calls == 1  # the key is never in what is reported; the failed call is counted


# --- the stall signature: what makes a repeated call new ---------------------------------------------------------------------------

async def test_a_new_result_is_progress(folders):
    """`tick` is proposed again and again with the same params and an answer that differs each time: the model is getting somewhere."""
    driven = await go(bundle(goal="m.puts >= 99"), folders, Script(reply(call("tick"))), stall=2, max_cycles=6)
    assert (driven.stop, driven.cycles) == (Stop.cycles, 6)  # (the same call with the same answer stalls after three: test_a_loop_without_progress_stops)


def executed(outcome=LedgerOutcome.success, result=None, errors=()) -> ExecutionResult:
    return ExecutionResult("p", CheckpointStage.executed, outcome, result, list(errors))


@pytest.mark.parametrize("changed", [
    ("method", ActionProposal(method="other", params={"n": 1}, rationale="r"), executed(result={"same": True})),
    ("params", ActionProposal(method="same", params={"n": 2}, rationale="r"), executed(result={"same": True})),
    ("outcome", ActionProposal(method="same", params={"n": 1}, rationale="r"), executed(LedgerOutcome.handler_error, result={"same": True})),
    ("result", ActionProposal(method="same", params={"n": 1}, rationale="r"), executed(result={"same": False})),
    ("errors", ActionProposal(method="same", params={"n": 1}, rationale="r"), executed(result={"same": True}, errors=["why"])),
], ids=lambda case: case[0])
def test_each_call_part_is_in_the_signature(changed):
    first = run_module._signature(ActionProposal(method="same", params={"n": 1}, rationale="r"), executed(result={"same": True}))
    assert run_module._signature(*changed[1:]) != first
    assert run_module._signature(ActionProposal(method="same", params={"n": 1}, rationale="other words"), executed(result={"same": True})) == first


# --- what the drive spent ----------------------------------------------------------------------------------------------------------

class Mute(Script):
    """A model whose provider reports no usage (as the CLI transports do), for the calls from `silent` on."""

    def __init__(self, *replies, silent: int = 0) -> None:
        super().__init__(*replies)
        self.silent = silent

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        done = await super().complete(messages, temperature=temperature, max_tokens=max_tokens, session=session)
        return done.model_copy(update={"usage": None}) if len(self.calls) > self.silent else done


async def test_usage_is_none_if_none_reported(folders):
    driven = await go(bundle(), folders, Mute(reply(call("put", path="a", text="b"))))
    assert driven.stop is Stop.met and driven.spent == Spent(calls=1, tokens=None)  # one call, and no count to give: none, never zero


async def test_usage_counts_reporting_calls(folders):
    model = Mute(reply(call("where")), reply(call("plain")), reply(call("put", path="a", text="b")), silent=2)
    driven = await go(bundle(), folders, model)
    assert driven.stop is Stop.met and driven.spent == Spent(calls=3, tokens=30)  # two calls of 15 tokens, the third silent


async def test_usage_is_the_store_s_own_aggregate(folders, monkeypatch):
    """The ledger is never scanned: what the drive spent is the difference of two of the store's audit aggregates."""
    asked = []

    def aggregate(self, start, end):
        asked.append((start, end))
        return AuditWindowUsage(calls=5, tokens=50) if len(asked) == 1 else AuditWindowUsage(calls=8, tokens=90)

    monkeypatch.setattr(SqliteStorageBackend, "audit_window_usage", aggregate)
    driven = await go(bundle(), folders, Script(reply(call("put", path="a", text="b"))))
    assert driven.spent == Spent(calls=3, tokens=40) and len(asked) == 2
    assert asked[0][0] < datetime(2000, 1, 1, tzinfo=timezone.utc) and asked[0][1] > datetime(3000, 1, 1, tzinfo=timezone.utc)  # the whole ledger


# --- several long strings in one record ----------------------------------------------------------------------------------------------

async def test_long_strings_cut_once_to_a_floor(folders):
    acted = {"acted": {"aggregation": "count", "filter": "type == 'action' && fields.outcome == 'success'", "default": 0}}
    b = bundle(goal="m.acted >= 1", measures=acted, memory={"policy": "tiered", "token_budget": 1000})
    await go(b, folders, Script(reply(call("bigs"))))
    with SqliteStorageBackend(b, base_dir=folders[0]) as storage:
        [line] = assemble_memory(b, storage) or []
    assert len(line) // 4 <= 250 and line.count("more chars") == 3  # it fits, and no string was cut twice
    assert "'a': '" + "a" * run_module.KEEP + "…[4968 more chars]'" in line  # the longest went to the floor and no further
    assert "'b': '" + "b" * run_module.KEEP + "…[3968 more chars]'" in line
    assert len(line.split("'c': '")[1].split("…")[0]) > run_module.KEEP * 4  # and the last was cut only by what the excess needed


# --- the store and the transport ----------------------------------------------------------------------------------------------------

class Closing(Script):
    """The transport `drive` builds when it is given none: its closing is counted."""

    closed = 0

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.parametrize("where", ["below", "itself", "through a link"])
async def test_a_store_inside_workspace_refused(folders, where):
    store, work = folders
    (store.parent / "link").symlink_to(work)
    inside = {"below": work / "sessions", "itself": work, "through a link": store.parent / "link" / "sessions"}[where]
    with pytest.raises(DriveRefused, match="inside the workspace"):
        await drive(bundle(), store=inside, workspace=work, adapter="inbox", transport=Script(reply()))
    assert list(work.iterdir()) == []  # nothing was made in it


@pytest.mark.parametrize("spoil", ["a file in its place", "a database that is none"])
async def test_a_store_not_made_is_refused(folders, spoil):
    store, work = folders
    b = bundle()
    if spoil == "a file in its place":
        store.write_text("not a folder")
    else:
        store.mkdir()
        (store / f"{b.name}.sqlite3").write_bytes(b"this is not a database" * 100)
    with pytest.raises(DriveRefused, match="store cannot be made"):
        await drive(b, store=store, workspace=work, adapter="inbox", transport=Script(reply()))


@pytest.mark.parametrize("ends", ["met", "refused"])
async def test_a_built_transport_is_closed(folders, monkeypatch, ends):
    store, work = folders
    built = Closing(reply(call("put", path="a", text="b")))
    monkeypatch.setattr(run_module, "build_transport", lambda inference, **_: built)
    if ends == "refused":
        store.write_text("not a folder")
        with pytest.raises(DriveRefused):
            await drive(bundle(), store=store, workspace=work, adapter="inbox")
    else:
        assert (await drive(bundle(), store=store, workspace=work, adapter="inbox")).stop is Stop.met
    assert built.closed == 1


async def test_a_transport_given_is_left_open(folders):
    given = Closing(reply(call("put", path="a", text="b")))
    assert (await go(bundle(), folders, given)).stop is Stop.met and given.closed == 0  # (its owner closes it)


async def test_the_actor_reaches_the_gate(folders):
    """A capability that lets one actor in: the drive's default is a name of its own, and the one given is the gate's `actor`."""
    gated = Capability(method="gated", risk=RiskTier.mutating, approval=ApprovalMode.auto, workspace=False, handler="tests.test_core_run:plain",
                       condition="actor.id == 'worker-7'", params_schema={"type": "object", "additionalProperties": False})
    b = bundle(capabilities=[*CAPS, gated], goal="m.puts >= 99")
    worker = Principal(id="worker-7", kind=PrincipalKind.service)
    await go(b, folders, Script(reply(call("gated"))), actor=worker, max_cycles=1)
    await go(b, (folders[0].parent / "other", folders[1]), Script(reply(call("gated"))), max_cycles=1)
    assert [r["outcome"] for r in seen(b, folders[0])] == ["success"]
    assert [r["outcome"] for r in seen(b, folders[0].parent / "other")] == ["rejected"]


def test_run_never_imports_devloop() -> None:
    """The driver is the core's and the dev loop is a bundle's: no import of it in `core/run.py`, lazy ones included."""
    named: set[str] = set()
    for node in ast.walk(ast.parse(Path(run_module.__file__).read_text())):
        if isinstance(node, ast.Import):
            named.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            named.add(node.module)
    assert not [name for name in named if name.split(".")[0] == "loom_devloop"]
