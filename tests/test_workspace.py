"""Capability workspaces (ADR 0008 §1): a capability that declares `workspace: true` has its
handler called with `workspace=<Path>`, a folder Loom resolves inside the store's own
data folder, creates, and never shows the model.

One test per rule of the ruling: the declaration and its load-time refusals
(`contracts/bundle.py`), the one resolver (`storage/workspace.py`), delivery and
creation (`safety/executor.py`), the handler-signature refusal at registry build
(`safety/registry.py`), the model never seeing the folder (prompt, ledger,
`/proposals`, `/definition`), and the cycle process and the API's release handing the
same folder. The finance bundle's own use is `test_finance_demo_e2e.py`'s.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from loom.api import create_app
from loom.api.lazy_storage import PendingStorage
from loom.audit import CheckpointStage, LedgerOutcome
from loom.config import load_bundle
from loom.contracts import (
    ApprovalMode,
    Bundle,
    Capability,
    OutputSchema,
    Principal,
    PrincipalKind,
    RiskTier,
)
from loom.contracts.action import ActionProposal
from loom.core.__main__ import _run
from loom.core.definition import definition_view
from loom.core.loop import run_cycle
from loom.errors import BundleInvalid
from loom.inference import parse_emission
from loom.safety import CapabilityRegistrationError, release
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend, workspace_dir

from .support import make_bundle, wire
from .test_core_loop import _ScriptedTransport
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

# What the handlers below were handed, in call order. Module-level because a handler is
# resolved by dotted import path (`Registry`), so it cannot close over a test's own list.
_CALLS: list[Path] = []


@pytest.fixture(autouse=True)
def _clear_calls():
    _CALLS.clear()
    yield
    _CALLS.clear()


def _note(message, workspace):
    assert workspace.is_dir(), "Loom creates the workspace before the handler runs"
    _CALLS.append(workspace)
    (workspace / "note.txt").write_text(message)
    return {"bytes": len(message)}


async def _async_note(message, workspace):
    return _note(message, workspace)


def _keyword_only(*, message, workspace):
    return _note(message, workspace)


def _any_keywords(**kwargs):
    return _note(kwargs["message"], kwargs["workspace"])


def _no_workspace(message):
    return {"bytes": len(message)}


def _positional_only(message, workspace, /):
    return _note(message, workspace)


def _optional_workspace(message, workspace=None):
    return {"bytes": len(message), "workspace": workspace}


def _optional_keyword_only(message, *, workspace=None):
    return {"bytes": len(message), "workspace": workspace}


def _workspace_and_kwargs(message, workspace, **extra):
    return _note(message, workspace)


def _post_message(*, workspace, text):
    # `workspace` is a chat workspace the model names, not Loom's folder.
    return {"posted": text, "to": workspace}


def _post_message_defaulting(*, text, workspace="general"):
    return {"posted": text, "to": workspace}


_PARAMS = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
}


def _cap(**over) -> Capability:
    fields = dict(
        method="leave_note",
        risk=RiskTier.mutating,
        approval=ApprovalMode.auto,
        params_schema=_PARAMS,
        handler="tests.test_workspace:_note",
        workspace=True,
    )
    fields.update(over)
    return Capability(**fields)


def _bundle(*capabilities: Capability, **over) -> Bundle:
    defaults = dict(
        measures={"count_x": {"aggregation": "count", "filter": "type == 'x'", "default": 0}},
        capabilities=list(capabilities) or [_cap()],
    )
    return make_bundle(
        "workspace-test", objectives={"has_x": "m.count_x > 0"}, directive="a terse test agent",
        **{**defaults, **over},
    )


_ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)
_PROPOSAL = ActionProposal(method="leave_note", params={"message": "hello"}, rationale="r")


# --- the declaration and its load-time refusals --------------------------------------


def test_workspace_is_off_unless_declared():
    assert _cap(workspace=False).workspace is False
    assert Capability(
        method="m", risk=RiskTier.read_only, approval=ApprovalMode.auto
    ).workspace is False


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"workspace": {"type": "string"}}},
        {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["workspace"]},
    ],
    ids=["property", "required"],
)
def test_workspace_param_refused_at_load(schema):
    with pytest.raises(ValidationError, match="must not declare a `workspace` param"):
        _cap(params_schema=schema)


def test_refusal_reaches_bundle_file_load(tmp_path):
    path = tmp_path / "bundle.yaml"
    path.write_text(
        """
name: refused
schema_version: v1
goal: {objectives: {quiet: "1 == 1"}}
behavior: {directive: "x"}
inference: {provider: local, model: m, endpoint: "http://127.0.0.1:8080/v1", location: local, structured_output: prompt_fallback}
capabilities:
  - method: leave_note
    risk: mutating
    approval: auto
    workspace: true
    handler: "tests.test_workspace:_note"
    params_schema:
      type: object
      properties: {message: {type: string}, workspace: {type: string}}
"""
    )

    with pytest.raises(BundleInvalid, match="must not declare a `workspace` param"):
        load_bundle(str(path))


def test_workspace_param_ok_no_flag():
    # The refusal is the workspace's, not a reserved word: a handler that takes its own
    # `workspace` param from the model is unchanged.
    schema = {"type": "object", "properties": {"workspace": {"type": "string"}}}
    assert _cap(workspace=False, params_schema=schema).params_schema == schema


@pytest.mark.parametrize("method", ["../x", "a/b", ".hidden", "..", "a\\b", "", " x"])
def test_non_plain_method_no_workspace(method):
    with pytest.raises(ValidationError, match="must be a plain name"):
        _cap(method=method)
    _cap(method=method, workspace=False)  # no folder to name: unchanged


@pytest.mark.parametrize("method", ["write_budget_alert", "fleet.restart", "a-b", "_x", "9lives"])
def test_plain_method_carries_workspace(method):
    assert _cap(method=method).workspace is True


@pytest.mark.parametrize("name", ["../x", "a/b", ".", "..", ".hidden", "a\\b", " x", "x\n", ""])
@pytest.mark.parametrize("with_workspace", [True, False], ids=["workspace", "no workspace"])
def test_bundle_name_not_plain_refused(name, with_workspace):
    # The name is the store file's (`<data folder>/<name>.sqlite3`), so it is refused with
    # or without a workspace: a bundle never points Loom at a path (ADR 0008 §1).
    capability = _cap() if with_workspace else _cap(workspace=False, handler="tests.test_workspace:_no_workspace")
    with pytest.raises(ValidationError, match="bundle name .* must be a plain name"):
        _bundle(capability, name=name)


def test_no_capabilities_name_rule_too():
    with pytest.raises(ValidationError, match="bundle name .* must be a plain name"):
        _bundle(capabilities=[], name="../x")


def test_store_file_inside_data_folder(tmp_path):
    # Why the rule is global: `<name>.sqlite3` is joined onto the data folder unchecked.
    for name in ("a", "a.b", "_x", "9-lives"):
        store = SqliteStorageBackend(_bundle(name=name), base_dir=tmp_path)
        assert store.path.parent == tmp_path
        store.close()


@pytest.mark.parametrize("name", ["finance-spending-monitor", "library-loan-desk-v0", "a.b", "_x"])
def test_plain_bundle_name_uses_workspace(name):
    assert _bundle(name=name).capabilities[0].workspace is True


# --- the one resolver -------------------------------------------------------------------


def test_default_workspace_in_store_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bundle = _bundle()

    folder = workspace_dir(bundle, "leave_note")

    assert not (tmp_path / ".loom").exists()  # resolving creates nothing
    store = SqliteStorageBackend(bundle)
    assert folder == store.path.parent / "workspaces" / "workspace-test" / "leave_note"
    assert folder.resolve() == (
        tmp_path.resolve() / ".loom" / "data" / "workspaces" / "workspace-test" / "leave_note"
    )
    store.close()


def test_store_path_moves_workspace(tmp_path):
    bundle = _bundle(storage={"options": {"path": str(tmp_path / "elsewhere" / "my.sqlite3")}})

    folder = workspace_dir(bundle, "leave_note")

    assert folder == tmp_path / "elsewhere" / "workspaces" / "workspace-test" / "leave_note"
    assert not (tmp_path / "elsewhere").exists()  # resolving creates nothing
    (tmp_path / "elsewhere").mkdir()  # a configured path's own folder is the operator's
    store = SqliteStorageBackend(bundle)
    assert folder == store.path.parent / "workspaces" / "workspace-test" / "leave_note"
    store.close()


def test_a_base_dir_is_the_stores_own(tmp_path):
    bundle = _bundle()
    store = SqliteStorageBackend(bundle, base_dir=tmp_path)

    folder = workspace_dir(bundle, "leave_note", tmp_path)

    assert folder == tmp_path / "workspaces" / "workspace-test" / "leave_note"
    assert folder.parent.parent.parent == store.path.parent
    store.close()


def test_default_folder_no_sharing(tmp_path):
    # The default store folder is one for every bundle, and finance's never-overwrite
    # alert would collide if two bundles' workspaces for one method name were one.
    first, second = _bundle(name="bundle-one"), _bundle(name="bundle-two")

    a = workspace_dir(first, "leave_note", tmp_path)
    b = workspace_dir(second, "leave_note", tmp_path)

    assert a != b
    assert a == tmp_path / "workspaces" / "bundle-one" / "leave_note"
    assert b == tmp_path / "workspaces" / "bundle-two" / "leave_note"


def test_configured_folder_no_sharing(tmp_path):
    first = _bundle(name="bundle-one", storage={"options": {"path": str(tmp_path / "one.sqlite3")}})
    second = _bundle(name="bundle-two", storage={"options": {"path": str(tmp_path / "two.sqlite3")}})

    a, b = workspace_dir(first, "leave_note"), workspace_dir(second, "leave_note")

    assert a != b
    assert a.parent.parent == b.parent.parent == tmp_path / "workspaces"


# --- delivery and creation --------------------------------------------------------------


@pytest.mark.parametrize(
    "handler", ["_note", "_async_note"], ids=["sync handler", "async handler"]
)
async def test_handler_receives_workspace(tmp_path, handler):
    bundle = _bundle(_cap(handler=f"tests.test_workspace:{handler}"))
    storage, _, executor = wire(tmp_path, bundle)
    expected = tmp_path / "workspaces" / "workspace-test" / "leave_note"
    assert not expected.exists()  # Loom's to create, right before the call

    result = await executor.run(_PROPOSAL, "p-1", GateDecision(mode=ApprovalMode.auto))

    assert result.outcome is LedgerOutcome.success, result.errors
    assert _CALLS == [expected]
    assert (expected / "note.txt").read_text() == "hello"
    storage.close()


async def test_unmakeable_folder_handler_error(tmp_path):
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    (tmp_path / "blocker").write_text("a file, so nothing can be created under it")
    executor = Executor(
        Registry(bundle), storage, workspace_for=lambda method: tmp_path / "blocker" / method
    )

    result = await executor.run(_PROPOSAL, "p-1", GateDecision(mode=ApprovalMode.auto))

    assert result.outcome is LedgerOutcome.handler_error
    assert _CALLS == []  # the handler never ran
    assert storage.query_audit(proposal_id="p-1")[-1].outcome is LedgerOutcome.handler_error
    storage.close()


def test_executor_no_resolver_refused(tmp_path):
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)

    with pytest.raises(CapabilityRegistrationError, match="workspace_for"):
        Executor(Registry(bundle), storage)

    plain = _bundle(_cap(workspace=False, handler="tests.test_workspace:_no_workspace"))
    Executor(Registry(plain), storage)  # nothing to resolve: builds as before
    storage.close()


# --- the signature refusal at registry build --------------------------------------------


@pytest.mark.parametrize(
    "handler", ["_note", "_async_note", "_keyword_only", "_any_keywords"]
)
def test_handler_keyword_workspace_builds(handler):
    Registry(_bundle(_cap(handler=f"tests.test_workspace:{handler}")))


@pytest.mark.parametrize("handler", ["_no_workspace", "_positional_only"])
def test_handler_no_workspace_arg_refused(handler):
    with pytest.raises(CapabilityRegistrationError, match=r"leave_note.*takes no keyword `workspace`"):
        Registry(_bundle(_cap(handler=f"tests.test_workspace:{handler}")))


def test_handler_uninspectable_refused():
    with pytest.raises(CapabilityRegistrationError, match="cannot be inspected"):
        Registry(_bundle(_cap(handler="builtins:int")))


def test_no_workspace_cap_need_not_accept():
    registry = Registry(_bundle(_cap(workspace=False, handler="tests.test_workspace:_no_workspace")))

    assert registry.workspace_methods == frozenset()


# --- the other direction -- a handler that requires `workspace=` -----------------------


@pytest.mark.parametrize(
    "handler", ["_note", "_async_note", "_keyword_only", "_workspace_and_kwargs"]
)
def test_required_not_declared_refused(handler):
    # Nothing would pass `workspace=`, so the approved call would die as a TypeError and
    # land as `handler_error`; the refusal is at build, and it names the fix.
    with pytest.raises(
        CapabilityRegistrationError, match=r"leave_note.*requires `workspace`.*declare `workspace: true`"
    ):
        Registry(_bundle(_cap(workspace=False, handler=f"tests.test_workspace:{handler}")))


@pytest.mark.parametrize(
    "handler",
    [
        "_optional_workspace",  # has a default: callable without it
        "_optional_keyword_only",
        "_any_keywords",  # `**kwargs` alone names no `workspace` to require
        "_no_workspace",
        "_positional_only",  # not keyword-capable, so not what the registry refuses
    ],
)
def test_optional_handler_builds_undeclared(handler):
    registry = Registry(_bundle(_cap(workspace=False, handler=f"tests.test_workspace:{handler}")))

    assert registry.workspace_methods == frozenset()


def test_uninspectable_handler_no_workspace():
    # Loom adds no argument to it, so there is nothing to refuse (it IS refused under
    # `workspace: true`, above: it cannot be shown to accept the keyword).
    Registry(_bundle(_cap(workspace=False, handler="builtins:int")))


# A `workspace` the MODEL supplies is valid without `workspace: true` -- the contract refuses
# one only under the flag (`Capability._workspace_is_loom_supplied`) -- so the rule above
# must not refuse a handler whose `workspace` the schema guarantees.

_MODEL_NAMES_IT = {
    "type": "object",
    "properties": {"workspace": {"type": "string"}, "text": {"type": "string"}},
    "required": ["workspace", "text"],
    "additionalProperties": False,
}
_MODEL_MAY_OMIT_IT = {**_MODEL_NAMES_IT, "required": ["text"]}


def _post_message_cap(**over) -> Capability:
    fields = dict(
        method="post_message",
        workspace=False,
        params_schema=_MODEL_NAMES_IT,
        handler="tests.test_workspace:_post_message",
    )
    fields.update(over)
    return _cap(**fields)


async def test_required_handler_model_supplies(tmp_path):
    # `workspace` in `params_schema.required`: `Registry.validate` guarantees the model's
    # value is present, so the call cannot die as a TypeError; it is the model's value
    # that arrives, not a Loom folder.
    bundle = _bundle(_post_message_cap())
    storage, registry, executor = wire(tmp_path, bundle)
    proposal = ActionProposal(
        method="post_message", params={"workspace": "acme", "text": "hi"}, rationale="r"
    )

    assert registry.validate(proposal).ok
    result = await executor.run(proposal, "p-1", GateDecision(mode=ApprovalMode.auto))

    assert result.outcome is LedgerOutcome.success, result.errors
    assert result.result == {"posted": "hi", "to": "acme"}
    assert registry.workspace_methods == frozenset()  # no Loom folder in play
    storage.close()


def test_omitted_workspace_refused():
    registry = Registry(_bundle(_post_message_cap()))
    omitted = ActionProposal(method="post_message", params={"text": "hi"}, rationale="r")

    result = registry.validate(omitted)

    assert not result.ok
    assert any("'workspace' is a required property" in e for e in result.errors), result.errors


def test_required_workspace_no_properties():
    schema = {"type": "object", "required": ["workspace", "text"]}

    Registry(_bundle(_post_message_cap(params_schema=schema)))


def test_optional_property_not_required():
    # In `properties` but not `required`: the model may omit it, so the handler's required
    # `workspace=` could still be a TypeError after approval. The reason names the fixes
    # that load -- and never `workspace: true`, which the contract refuses alongside a
    # `workspace` param (so following it would leave the bundle unable to load at all).
    capability = _post_message_cap(params_schema=_MODEL_MAY_OMIT_IT)

    with pytest.raises(
        CapabilityRegistrationError,
        match=r"post_message.*requires `workspace`.*may omit.*`required`.*default",
    ) as refused:
        Registry(_bundle(capability))

    assert "workspace: true" not in str(refused.value)
    with pytest.raises(ValidationError, match="must not declare a `workspace` param"):
        _post_message_cap(params_schema=_MODEL_MAY_OMIT_IT, workspace=True)


@pytest.mark.parametrize(
    ("schema", "handler"),
    [
        (_MODEL_NAMES_IT, "_post_message"),  # fix 1: require it in params_schema
        (_MODEL_MAY_OMIT_IT, "_post_message_defaulting"),  # fix 2: a default on the handler
    ],
    ids=["required in the schema", "default on the handler"],
)
def test_each_fix_the_refusal_names_loads(schema, handler):
    Registry(
        _bundle(_post_message_cap(params_schema=schema, handler=f"tests.test_workspace:{handler}"))
    )


def test_required_no_param_declare_flag():
    # No `workspace` in the schema at all: nothing supplies it, and the flag is the one fix
    # that loads (the contract refuses it only alongside a `workspace` param).
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    capability = _post_message_cap(params_schema=schema)

    with pytest.raises(CapabilityRegistrationError, match="declare `workspace: true`"):
        Registry(_bundle(capability))

    Registry(
        _bundle(
            _post_message_cap(
                params_schema=schema, workspace=True, handler="tests.test_workspace:_note"
            )
        )
    )


@pytest.mark.parametrize("workspace", [True, False])
def test_both_rules_one_inspection(workspace, monkeypatch):
    bundle = _bundle(_cap(workspace=workspace, handler="tests.test_workspace:_optional_workspace"))
    inspected = []
    real_signature = inspect.signature

    def counting(fn, *args, **kwargs):
        inspected.append(fn)
        return real_signature(fn, *args, **kwargs)

    monkeypatch.setattr(inspect, "signature", counting)
    Registry(bundle)

    assert inspected == [_optional_workspace]


# --- the proposal never names the folder; the gate and the re-ask agree -----------------


def test_named_workspace_refused_open():
    # `_PARAMS` closes nothing: without this rule the model's own value would reach the
    # handler call and collide with Loom's keyword.
    bundle = _bundle()
    proposal = {
        "method": "leave_note",
        "params": {"message": "m", "workspace": "/etc"},
        "rationale": "r",
    }

    gate = Registry(bundle).validate(ActionProposal(**proposal))
    reply = json.dumps({"proposals": [proposal], "output": {"recommendation": "r", "rationale": "r"}})
    with pytest.raises(ValueError) as reask:
        parse_emission(reply, OutputSchema(), bundle.capabilities)

    assert gate.ok is False
    assert gate.errors == ["params.workspace: this capability's workspace is supplied by Loom, never proposed"]
    assert gate.errors[0] in str(reask.value)  # the model is told exactly what the gate refuses


# --- the model never sees the folder ----------------------------------------------------


async def test_loom_folder_in_no_prompt_or_row(tmp_path):
    # Loom's own guarantee (W3): it never writes the folder anywhere. A handler's own
    # return value, such as finance's {"path": ...}, is its report and stays allowed
    # (ADR 0008 §1); this handler returns nothing, so any hit below is Loom's.
    bundle = _bundle(_cap(approval=ApprovalMode.human))
    storage, registry, executor = wire(tmp_path, bundle)
    emission = {
        "proposals": [
            {"method": "leave_note", "params": {"message": "hello"}, "rationale": "x is 0"}
        ],
        "output": {"recommendation": "note", "rationale": "off target"},
    }
    transport = _ScriptedTransport([json.dumps(emission)])

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport)

    assert result.executions[0].outcome is LedgerOutcome.pending  # parked, not run
    (pending,) = release.list_pending(storage)
    assert pending.params == {"message": "hello"}  # what `/proposals` shows
    prompt = json.dumps([m.model_dump(mode="json") for call in transport.calls for m in call])
    assert "leave_note" in prompt  # the capability IS offered ...
    assert "workspace" not in prompt.lower() and str(tmp_path) not in prompt  # ... without the folder

    await release.approve(
        bundle, storage, registry, executor, proposal_id=pending.proposal_id,
        actor=Principal(id="op", kind=PrincipalKind.human, authenticated=True),
    )
    assert _CALLS == [tmp_path / "workspaces" / "workspace-test" / "leave_note"]  # ran, in the folder
    rows = storage.query_audit(proposal_id=pending.proposal_id)
    assert rows[-1].checkpoint_stage is CheckpointStage.executed
    for row in rows:
        text = row.model_dump_json()
        assert "workspace" not in text and str(tmp_path) not in text
    storage.close()


def test_definition_shows_has_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bundle = _bundle(_cap(), _cap(method="plain", workspace=False, handler="tests.test_workspace:_no_workspace"))

    view = definition_view(bundle)
    storage = SqliteStorageBackend(bundle, shared_across_threads=True)
    with TestClient(create_app(bundle, storage), base_url="http://127.0.0.1") as client:
        body = client.get("/definition").json()
    storage.close()

    assert [(c.method, c.workspace) for c in view.capabilities] == [("leave_note", True), ("plain", False)]
    assert [(c["method"], c["workspace"]) for c in body["capabilities"]] == [
        ("leave_note", True),
        ("plain", False),
    ]
    assert "workspaces" not in json.dumps(body)  # a flag, never the folder


# --- the cycle process and the API's release hand the same folder -----------------------

_EMISSION = json.dumps(
    {
        "proposals": [
            {"method": "leave_note", "params": {"message": "hello"}, "rationale": "x is 0"}
        ],
        "output": {"recommendation": "note", "rationale": "off target"},
    }
)
_OPERATOR = {"actor": {"id": "operator-1", "kind": "human", "authenticated": True}}


async def test_release_api_resolves_cycle_folder(
    tmp_path, monkeypatch
):
    """Two processes in production: `python -m loom.core` runs a handler the gate lets
    through (`auto`), `python -m loom.api` runs the one a human released (`human`). Both
    are built by their own entrypoint (`_run`, `create_app`) over the one store."""
    monkeypatch.chdir(tmp_path)  # the store's default folder is cwd-relative
    automatic = _bundle(_cap(approval=ApprovalMode.auto))
    parked = _bundle(_cap(approval=ApprovalMode.human))
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg: _ScriptedTransport([_EMISSION]))

    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: automatic)
    assert await _run("bundle.yaml") == 0
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: parked)
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg: _ScriptedTransport([_EMISSION]))
    assert await _run("bundle.yaml") == 0
    assert len(_CALLS) == 1  # the cycle ran the automatic one and parked the other

    app = create_app(parked, PendingStorage(parked))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        (waiting,) = client.get("/proposals").json()
        resp = client.post(f"/proposals/{waiting['proposal_id']}/approve", json=_OPERATOR)
    assert resp.status_code == 200 and resp.json()["outcome"] == "success", resp.text

    cycle_folder, api_folder = _CALLS
    assert cycle_folder == api_folder
    assert api_folder.resolve() == (
        tmp_path.resolve() / ".loom" / "data" / "workspaces" / "workspace-test" / "leave_note"
    )
    assert (api_folder / "note.txt").read_text() == "hello"
