"""The dev loop's worker over the native harness, picked by the worker bundle's handler line alone (`loom_devloop.worker:native.<coder>`).

The real handler over a real repository with a bare origin, the real native harness, driver and a coder bundle of the test's own
(`tests/bundles/bundle.<name>.yaml` in the checkout); only the model is scripted (the `ChatTransport` seam, or a provider's wire over
`httpx.MockTransport`), and the OS sandbox and `uv` the test capability needs are the stand-ins the dev loop's other tests use. What the
worker reports reaches the parent through a real Agent API; the report is read from the output fields the coder bundle declares. The last
test is the whole loop with a native worker; the harness's own stops are `tests/test_harness_native.py`'s.
"""

from __future__ import annotations

import ast
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from loom.config import load_bundle
from loom.contracts import ActionProposal, Bundle, OutputSchema
from loom.core.children import ParentedRegistry
from loom.inference.http import HttpChatTransport
from loom.inference.transport import ChatTransport
from loom.inference.types import Completion, TokenUsage
from loom.safety.registry import CapabilityRegistrationError
from loom.storage import SqliteStorageBackend
from loom_devloop import sandbox, worker

from . import devloop_support
from .children_support import Host
from .devloop_support import BUNDLES, DEMO_EDITS, ROOT, UNIT, WORKTREE, World, Claude, Log, copy_repo, git, make_repo, start_worker, the_report, work as work_proposal
from .doors import CHECKLIST, lane_template_for
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .support import copy_tree
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)

WORKER = BUNDLES / "bundle.devloop-worker.yaml"
CLAUDE_CODE, NATIVE = "loom_devloop.worker:work", "loom_devloop.worker:native.test-coder"
GREEN = {"green": {"aggregation": "latest", "field": "fields.result.passed", "filter": "type == 'action' && fields.method == 'run_tests' && fields.outcome == 'success'", "default": 0}}
INBOX = {"name": "inbox", "trigger": {"mode": "push"}, "normalize": {"mode": "passthrough", "type_from": "$.kind"}}
NOTHING = {"type": "object", "properties": {}, "additionalProperties": False}
REPORT = json.loads(the_report())  # {message, covers, mutation}: what the coder concludes with, as output fields
OUTPUT_FIELDS = {  # the coder bundle's `output_schema`: the emission's own validation, and its re-ask, hold the report's shape
    "message": {"type": "string", "description": "The commit message.", "required": True},
    "covers": {"type": "array", "item_type": "string", "description": "Each checklist line you finished, verbatim.", "required": True},
    "mutation": {"type": "string", "description": "The one change that made your main test fail, and that test.", "required": True},
}
SANDBOX = '#!/bin/sh\nprintf "%s\\n" "$2" >> "$STANDIN_LOG"\nshift 2\nexec "$@"\n'  # a sandbox that applies nothing and logs its profile
GREEN_PYTEST = (  # a `uv` whose pytest reports one passing test
    '#!/bin/sh\nfor a; do case "$a" in --junitxml=*) xml="${a#--junitxml=}" ;; esac; done\n'
    'printf \'<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"/></testsuites>\' > "$xml"\n'
)


def executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def call(method: str, **params) -> dict:
    return {"method": method, "params": params, "rationale": "r"}


def put(*, path: str, text: str, workspace: Path) -> dict:
    """The coder's one editing capability: write `text` at `path` under the workspace."""
    target = workspace / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return {"path": path, "bytes": len(text)}


class Script(ChatTransport):
    """Replies in order (the last one again once they run out), each call kept."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=self.replies[min(len(self.calls), len(self.replies)) - 1], usage=TokenUsage(prompt_tokens=10, completion_tokens=5))


def audit_methods(bundle, store: Path) -> list[str]:
    """The methods of the actions the ledger of the store shows executed, oldest first."""
    with SqliteStorageBackend(bundle, base_dir=store) as storage:
        rows = storage.query_audit()
        proposed = {r.proposal_id: r.model_output["method"] for r in rows if r.model_output}
        return [proposed[r.proposal_id] for r in rows if r.checkpoint_stage.value == "executed"]


EDITS = [call("put", path="src/demo.py", text="VALUE = 1\n"), call("put", path="tests/test_demo.py", text="def test_demo():\n    assert True\n")]


def said(*calls: dict, report: dict = REPORT) -> str:
    """A model reply: these calls, and a conclusion whose output carries the report's fields (every emission must, once the bundle declares them)."""
    return json.dumps({"proposals": list(calls), "output": {"recommendation": "go", "rationale": "r", **report}})


def finished() -> Script:
    """A model that writes the demo and its test, calls the covering tests, and concludes with the report."""
    return Script(said(*EDITS), said(call("run_tests")))


def coder_bundle(name: str = "test-coder", **more) -> dict:
    """The smallest coder bundle: one capability that writes a file, the test capability, a goal that stands once the tests pass."""
    put = {"method": "put", "risk": "mutating", "approval": "auto", "workspace": True, "handler": "tests.test_devloop_native_swap:put",
           "params_schema": {"type": "object", "properties": {"path": {"type": "string"}, "text": {"type": "string"}}, "required": ["path", "text"], "additionalProperties": False}}
    tests = {"method": "run_tests", "risk": "mutating", "approval": "auto", "workspace": True, "handler": "loom_devloop.native:run_tests", "params_schema": NOTHING}
    return {"name": name, "schema_version": "v1", "goal": {"objectives": {"tested": "m.green == 1"}}, "measures": GREEN,
            "behavior": {"directive": "You are a coding worker. Do the newest task, then call run_tests."}, "adapters": [INBOX],
            "output_schema": {"fields": OUTPUT_FIELDS}, "capabilities": [put, tests], "inference": {"provider": "local", "endpoint": "http://127.0.0.1:8080/v1", "model": "m", "location": "local", "structured_output": "prompt_fallback"},
            "limits": {"max_calls": 40, "window": "1d"}, **more}


def put_coder(checkout: Path, name: str = "test-coder", **more) -> None:
    (checkout / "tests" / "bundles").mkdir(parents=True, exist_ok=True)
    (checkout / "tests" / "bundles" / f"bundle.{name}.yaml").write_text(yaml.safe_dump(coder_bundle(name, **more)))


def model(monkeypatch, transport):
    """`transport` as the model of the next native drive, wherever Loom would build the bundle's own."""
    for place in ("loom.harness.native.build_transport", "loom.core.run.build_transport"):
        monkeypatch.setattr(place, lambda config, **kw: transport)
    return transport


def provider(monkeypatch, client: httpx.AsyncClient) -> None:
    model(monkeypatch, HttpChatTransport(endpoint="https://provider.example/v1", model="m", api_key="sk-secret", http_client=client))


def chat(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}})


@dataclass
class Rig:
    repo: Path
    standins: Claude
    log: Log
    workspace: Path

    @property
    def worktree(self) -> Path:
        return self.repo / ".claude" / "worktrees" / WORKTREE

    def reports(self) -> list[dict]:
        return self.log.fields("type == 'report'")

    def report(self, state: str | None = None) -> dict:
        [found] = [r for r in self.reports() if state in (None, r["state"])]
        return found

    def session_file(self, coder: str | None = "test-coder") -> Path:
        return self.workspace / (f"{WORKTREE}.session" if coder is None else f"{WORKTREE}.{coder}.session")


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    root = tmp_path_factory.mktemp("repo-template")
    make_repo(root)
    return root


@pytest.fixture(scope="module")
def host():
    with Host() as served:
        yield served


@pytest.fixture(scope="module")
def served_log(host, tmp_path_factory):
    made = Log(tmp_path_factory.mktemp("log"), host)
    yield made
    made.close()


@pytest.fixture
def rig(tmp_path, monkeypatch, repo_template, served_log):
    repo = copy_repo(repo_template, tmp_path)
    monkeypatch.chdir(repo)
    standins = Claude().install(monkeypatch)
    bin = tmp_path / "bin"
    bin.mkdir()
    executable(bin / "sandbox-standin", SANDBOX)  # the sandbox the test capability needs, applying nothing, and a `uv` whose pytest passes
    executable(bin / "uv", GREEN_PYTEST)
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STANDIN_LOG", str(tmp_path / "sandbox.log"))
    monkeypatch.setenv("LOOM_TOKEN", served_log.token)  # the loop signs its Claude Code sessions in with the token its Loom issued (log.token())
    monkeypatch.setattr(sandbox, "PREFIX", (str(bin / "sandbox-standin"), "-p"))
    monkeypatch.setattr(sandbox, "CHECK", ("/usr/bin/true",))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    put_coder(repo)
    return Rig(repo, standins, served_log.reset(), workspace)


def registry_for(handler: str, parent) -> ParentedRegistry:
    """The registry of the real worker bundle with the one line that names its handler replaced: all a swap changes."""
    data = yaml.safe_load(WORKER.read_text())
    assert data["capabilities"][0]["handler"] == CLAUDE_CODE
    data["capabilities"][0]["handler"] = handler
    return ParentedRegistry(Bundle.model_validate(data), parent)


async def work(rig: Rig, handler: str = NATIVE, *, findings: list[str] | None = None, lines: list[str] | None = None) -> dict:
    """The worker's `work` as the engine calls it: the model's proposal checked against the bundle's schema, then the handler it names."""
    params = {"unit": UNIT, "lane": "harness", "goal": 2, "lines": lines or [CHECKLIST[0]], **({"findings": findings} if findings else {})}
    registry = registry_for(handler, rig.log.parent)
    checked = registry.validate(ActionProposal(method="work", params=params, rationale="r"))
    assert checked.ok, checked.errors
    return await registry.handler("work")(**params, workspace=rig.workspace)


# --- the worker over the native harness -------------------------------------------------------------------------------------------------


async def test_a_unit_goes_to_the_native_worker(rig, monkeypatch):
    scripted = model(monkeypatch, finished())

    result = await work(rig, lines=[CHECKLIST[1], CHECKLIST[2]])

    report = rig.report()
    assert (report["state"], report["unit"], report["goal"], report["lane"], report["worktree"]) == ("reported", UNIT, 2, "harness", WORKTREE)
    assert report["paths"] == ["src/demo.py", "tests/test_demo.py"] and report["outside"] == []  # read from git, staged by Loom
    assert report["covers"] == [CHECKLIST[0]] and report["mutation"].startswith("dropped the guard") and report["commit_message"].startswith("feat(#2)")
    assert re.fullmatch(r"native-[0-9a-f]{32}", report["session"]) and rig.session_file().read_text() == report["session"]
    assert (report["usage"]["tokens"]["total_tokens"], report["usage"]["cost"]) == (30, None)  # the harness gives one total, and no cost
    assert result == {"unit": UNIT, "state": "reported", "session": report["session"], "paths": 2}
    assert git(rig.worktree, "symbolic-ref", "--short", "HEAD").strip() == UNIT
    assert git(rig.worktree, "rev-parse", "HEAD") == git(rig.repo, "rev-parse", "origin/main")  # nothing was committed
    assert rig.standins.calls("harness") == [] and not rig.session_file(None).exists()  # Claude Code was not called, and holds no session here
    store = rig.workspace / f"{WORKTREE}.test-coder" / report["session"]
    assert audit_methods(load_bundle(rig.repo / "tests" / "bundles" / "bundle.test-coder.yaml"), store) == ["put", "put", "run_tests"]  # every edit and test is audited
    task = scripted.calls[0][-1].content  # the first observation of the coder: the unit's task
    for text in (f"branch {UNIT}", "goal #2, lane harness", f"- {CHECKLIST[1]}", f"- {CHECKLIST[2]}", "Never commit or push", "fill", "output fields", "run_tests"):
        assert text in task
    assert CHECKLIST[0] not in task and "uv run" not in task and "JSON" not in task and "recommendation" not in task


@pytest.mark.parametrize("handler, native", [(CLAUDE_CODE, False), (NATIVE, True)], ids=["claude-code", "native"])
async def test_one_handler_line_picks_the_harness(rig, monkeypatch, handler, native):
    """The same worker code, the same proposal, the same report: which harness did the work is the one line of the bundle that differs."""
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report()})
    scripted = model(monkeypatch, finished())

    await work(rig, handler)

    report = rig.report()
    assert (report["state"], report["paths"]) == ("reported", ["src/demo.py", "tests/test_demo.py"]) and report["covers"] == [CHECKLIST[0]]
    assert (len(rig.standins.calls("harness")), len(scripted.calls), report["session"].startswith("native-")) == ((0, 2, True) if native else (1, 0, False))


def test_the_worker_names_no_model_or_coder():
    """No provider or coder bundle is named in the code: the only string with a bundle file's suffix is the pattern's own."""
    tree = ast.parse(Path(worker.__file__).read_text())
    docstrings = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    texts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings]
    assert not [t for t in texts if re.search(r"openrouter|openai|gpt|gemini|ollama|anthropic|api_key|claude-cli", t, re.IGNORECASE)]
    assert [t for t in texts if ".yaml" in t] == [".yaml"] and yaml.safe_load(WORKER.read_text())["capabilities"][0]["handler"] == CLAUDE_CODE


async def test_a_swapped_unit_begins_afresh(rig, monkeypatch):
    """A unit whose Claude Code session is kept, its bundle then swapped: the native worker neither resumes it nor loses it."""
    rig.standins.queue("harness-work", {"mode": "crash"})
    await work(rig, CLAUDE_CODE)
    lost = rig.report("failed")
    assert rig.session_file(None).read_text() == lost["session"]

    scripted = model(monkeypatch, finished())
    await work(rig, NATIVE)

    done = rig.report("reported")
    assert done["session"].startswith("native-") and rig.session_file().read_text() == done["session"] and rig.session_file(None).read_text() == lost["session"]
    assert "Finish these checklist lines" in scripted.calls[0][-1].content and "ended before you reported" not in scripted.calls[0][-1].content


async def test_a_failed_native_unit_is_resumed(rig, monkeypatch):
    """A provider's usage limit mid-unit: reported as the existing `limit` state with the work so far in the worktree, and the next call
    goes on in the same session, told to continue."""
    sent = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return chat(said(*EDITS)) if len(sent) == 1 else httpx.Response(429, text='{"error": {"message": "rate limit exceeded"}}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        provider(monkeypatch, client)
        await work(rig)
    limited = rig.report("limit")
    assert "usage limit" in limited["reason"] and limited["paths"] == [] and "sk-secret" not in limited["reason"]
    assert "commit_message" not in limited and "covers" not in limited  # there is nothing here to publish
    assert rig.session_file().read_text() == limited["session"] and (rig.worktree / "src" / "demo.py").read_text() == "VALUE = 1\n"

    scripted = model(monkeypatch, Script(said(call("run_tests"))))
    await work(rig)

    done = rig.report("reported")
    assert done["session"] == limited["session"] and done["paths"] == ["src/demo.py", "tests/test_demo.py"]  # the first call's work is in the report
    task = scripted.calls[0][-1].content
    assert "ended before you reported" in task and "run_tests" in task and "'path': 'src/demo.py'" in task  # told to continue, with the store's memory


@pytest.mark.parametrize("limits, replies, why", [
    ({"max_calls": 1, "window": "1d"}, [said(EDITS[0])], "stopped, limits: max_calls reached"),  # the bundle's own limits
    ({"max_calls": 40, "window": "1d"}, [said(EDITS[0])], "stopped, stalled: 3 cycles in a row"),  # the same call again, to the same outcome
    ({"max_calls": 40, "window": "1d"}, [said()], "the model proposed nothing"),  # no progress
], ids=["limits", "a loop", "nothing"])
async def test_other_stops_are_failures(rig, monkeypatch, limits, replies, why):
    put_coder(rig.repo, limits=limits)
    model(monkeypatch, Script(*replies))
    await work(rig)
    report = rig.report()
    assert report["state"] == "failed" and why in report["reason"] and "usage limit" not in report["reason"]
    assert report["paths"] == [] and "commit_message" not in report and rig.session_file().read_text() == report["session"]  # nothing to publish, the session kept


@pytest.mark.parametrize("serve, why", [
    (lambda request: httpx.Response(401, text='{"error": "invalid key"}'), "native run failed: TransportError"),  # a revoked key is no limit
    (lambda request: httpx.Response(500, text="upstream down"), "native run failed: TransportError"),
    (lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("the provider is slow")), "the provider is slow"),
    (lambda request: httpx.Response(200, text="<html>gateway</html>"), "malformed chat-completions response"),
], ids=["revoked key", "server error", "timeout", "malformed"])
async def test_a_failing_provider_is_a_failure(rig, monkeypatch, serve, why):
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        provider(monkeypatch, client)
        await work(rig)
    report = rig.report()
    assert report["state"] == "failed" and why in report["reason"] and "usage limit" not in report["reason"] and "sk-secret" not in report["reason"]
    assert report["session"].startswith("native-")


@pytest.mark.parametrize("error, state, why", [
    ({"code": 429, "message": "Rate limit exceeded"}, "limit", "usage limit"),  # a limit, as a 429 is
    ({"code": 503, "message": "upstream overloaded"}, "failed", "returned 503: upstream overloaded"),  # any other error, in the provider's words
], ids=["limit", "other error"])
async def test_a_200_error_reads_as_its_state(rig, monkeypatch, error, state, why):
    """A provider that answers 200 with its error where the completion belongs: the unit ends as that error says, as the same error in a 4xx would."""
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"error": error}))) as client:
        provider(monkeypatch, client)
        await work(rig)
    report = rig.report(state)
    assert why in report["reason"] and ("usage limit" in report["reason"]) is (state == "limit") and "sk-secret" not in report["reason"]
    assert report["paths"] == [] and report["session"].startswith("native-")


def _unloadable(rig: Rig, monkeypatch) -> None:
    (rig.repo / "tests" / "bundles" / "bundle.test-coder.yaml").write_text("name: [unclosed\n")


def _two_inboxes(rig: Rig, monkeypatch) -> None:
    put_coder(rig.repo, adapters=[INBOX, {**INBOX, "name": "second"}])


@pytest.mark.parametrize("spoil, why", [
    (lambda rig, patch: patch.setattr(sandbox, "CHECK", ("/usr/bin/false",)), "cannot be applied here"),
    (lambda rig, patch: (rig.repo / "tests" / "bundles" / "bundle.test-coder.yaml").unlink(), "bundle.test-coder.yaml of the native worker does not load"),
    (_unloadable, "of the native worker does not load"),
    (_two_inboxes, "has 2 push adapters"),
], ids=["no sandbox", "no bundle", "bad bundle", "two inboxes"])
async def test_an_unfit_native_unit_is_refused(rig, monkeypatch, spoil, why):
    """What would only fail in the middle of the work is refused before the coder's model is asked anything."""
    scripted = model(monkeypatch, finished())
    spoil(rig, monkeypatch)
    await work(rig)
    report = rig.report()
    assert report["state"] == "failed" and why in report["reason"] and scripted.calls == []
    assert report["session"] is None and not rig.session_file().exists()


async def test_a_coder_without_a_model_is_refused(rig, monkeypatch):
    put_coder(rig.repo, inference={"provider": "acme", "model": "m"})  # no endpoint, and no default for the name: its load refuses it
    await work(rig)
    report = rig.report()
    assert report["state"] == "failed" and "has no default endpoint" in report["reason"] and report["session"] is None


@pytest.mark.parametrize("name", ["_private", "Upper", "a/b", "..", "-lead", "with space", "with.dot", ""])
def test_a_native_name_is_a_file_stem(name):
    with pytest.raises(AttributeError):
        getattr(worker.native, name)
    with pytest.raises(CapabilityRegistrationError, match="not found on module"):
        registry_for(f"loom_devloop.worker:native.{name}", None)


@pytest.mark.parametrize("resumed, findings", [(False, []), (False, ["no test"]), (True, ["no test"]), (True, [])], ids=["first", "first-again", "bounce", "continue"])
def test_the_native_task_states_the_rules(resumed, findings):
    """The native task is the Claude Code task with only what the native worker lacks put differently: the same commit rules (each from its
    source), and the report asked for as the three output fields instead of a JSON final message."""
    root = Path(worker.__file__).resolve().parents[2]
    args = (UNIT, "harness", 2, [CHECKLIST[0]], findings)
    claude = worker.prompt_for(*args, resumed=resumed, root=root)
    native = worker.prompt_for(*args, resumed=resumed, root=root, native=True)
    assert worker.commit_rules(root, 2) in native and "`Refs #2`" in native and "never a grade" in native
    assert native != claude and "JSON" in claude and "JSON" not in native and "recommendation" not in native and "uv run" not in native
    swapped_back = native.replace(worker.NATIVE_TESTS, worker.TESTS).replace(worker.NATIVE_REPORT, worker.REPORT).replace(worker.NATIVE_AGAIN, worker.AGAIN)
    assert swapped_back == claude  # nothing else differs
    assert all(name in native for name in OUTPUT_FIELDS) or resumed  # a first call names the three fields (the store holds them for a resumed one)


@pytest.mark.parametrize("output, reported", [
    (json.dumps({"recommendation": "go", "rationale": "r", **REPORT}), True),
    (json.dumps({"recommendation": the_report(), "rationale": "r"}), False),  # the report inside the recommendation's text is no report
    (json.dumps({"recommendation": "go", "rationale": "r", **{**REPORT, "covers": CHECKLIST[0]}}), False),  # covers a string, not a list
    (json.dumps({"recommendation": "go", "rationale": "r", **{k: v for k, v in REPORT.items() if k != "mutation"}}), False),
    ("every active objective passes", False),  # the goal stood before the model was asked: there is no conclusion
], ids=["fields", "in the text", "wrong type", "missing", "no conclusion"])
def test_the_report_is_the_output_fields(output, reported):
    """The harness's final message is the model's whole output as JSON; the report is its three fields, whatever else it holds."""
    assert (worker.parse_report(output) is not None) is reported


@pytest.mark.filterwarnings("ignore::loom.contracts.UnusedMeasureWarning")  # (a measure of the shipped bundle only shows the model what to read)
async def test_the_shipped_coder_fits_the_worker(rig):
    """The coder bundle the loop ships loads through the worker's own path and declares exactly the fields the worker reads, as the fixture
    does: a conclusion made of them is a report, so the bundle and the worker cannot drift apart unseen."""
    harness = await worker.build_harness(worker.Choice("native-coder"), ROOT, rig.log.parent, rig.workspace, WORKTREE)

    def shape(fields) -> dict:
        return {name: (field.type.value, field.required, field.item_type and field.item_type.value) for name, field in fields.items()}

    declared = harness.bundle.output_schema.fields
    assert shape(declared) == shape(OutputSchema.model_validate({"fields": OUTPUT_FIELDS}).fields) == {"message": ("string", True, None), "covers": ("array", True, "string"), "mutation": ("string", True, None)}
    sample = {name: ["x"] if field.type.value == "array" else "x" for name, field in declared.items()}
    assert worker.parse_report(json.dumps({"recommendation": "go", "rationale": "r", **sample})) is not None


async def test_a_conclusion_without_a_report_fails(rig, monkeypatch):
    """A model that never fills the report's fields is re-asked by the emission's own validation, then the unit is a failure: no report is made up."""
    model(monkeypatch, Script(said(*EDITS, report={})))
    await work(rig)
    report = rig.report()
    assert report["state"] == "failed" and "no reply of the model validated" in report["reason"] and "commit_message" not in report


# --- the whole loop ---------------------------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def lane_template(tmp_path_factory):
    return lane_template_for(tmp_path_factory)


@pytest.fixture
def swapped(tmp_path, lane_template, host, monkeypatch):
    """The dev loop's three bundles copied, the worker's handler line the only one changed, over the world the loop's own tests use."""
    loop = tmp_path / "loop-bundles"
    copy_tree(BUNDLES, loop)
    edited = (loop / "bundle.devloop-worker.yaml").read_text().replace(f"handler: {CLAUDE_CODE}\n", f"handler: {NATIVE}\n")
    assert edited != (BUNDLES / "bundle.devloop-worker.yaml").read_text()
    (loop / "bundle.devloop-worker.yaml").write_text(edited)
    monkeypatch.setattr(devloop_support, "PARENT", loop / "bundle.devloop.yaml")
    made = World(tmp_path, lane_template, host, monkeypatch)
    try:
        made.start()
        yield made
    finally:
        left = made.stop()
    assert left == [], f"children left running after the test: {left}"


@pytest.mark.filterwarnings("ignore::loom.contracts.UnusedMeasureWarning")
def test_the_loop_works_a_unit_natively(swapped, monkeypatch):
    """The parent starts a worker whose bundle names the native harness: its model proposes `work`, the coder (scripted) writes the demo
    and its test and passes them, and the report that reaches the parent is the one a Claude Code worker sends."""
    world = swapped
    put_coder(world.work_dir)
    with (world.work_dir / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write("__pycache__/\n")  # (the covering tests run for real here, sealed, and the lane's repository has no .gitignore)
    model(monkeypatch, finished())
    world.queue("model-parent", start_worker())
    world.queue("model-worker", work_proposal())

    world.cycle("one", polls=("github",))
    world.wait_for_state(UNIT, "reported")

    [report] = [row["fields"] for row in world.rows("type == 'report'")]
    assert report["paths"] == ["src/demo.py", "tests/test_demo.py"] and report["outside"] == [] and report["worktree"] == WORKTREE
    assert report["covers"] == [CHECKLIST[0]] and report["session"].startswith("native-") and report["usage"]["tokens"]["total_tokens"] == 30
    assert world.calls("harness") == []  # Claude Code was never started
