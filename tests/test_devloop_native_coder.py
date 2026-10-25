"""The native worker bundle (`tests/bundles/bundle.native-coder.yaml`): a task in, a staged change and a report out, through capabilities only.

`NativeHarness` drives the shipped bundle over a real git repository and a file server speaking MCP (the stdlib fixture's `files` mode; the
`real_inference` test uses the real one under Bun, skipped with its reason where it is not installed), behind the stand-ins
`tests/test_devloop_native.py` uses (a sandbox that applies nothing, a `uv` that hands pytest to the interpreter running the suite). Only the
model is scripted, through the `ChatTransport` seam; the one `real_inference` test reaches the remote service the bundle's own `inference`
block names and is skipped, with its reason, without the provider's `<PROVIDER>_API_KEY`. The file tools' own cases, the reference server's
included, are `tests/test_devloop_files.py`'s, the driver's `tests/test_core_run.py`'s.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

from loom.config import load_bundle
from loom.contracts import ApprovalMode, RiskTier
from loom.harness import HarnessRun, HarnessRunFailed, NativeHarness
from loom.inference.http import HttpChatTransport
from loom.inference.transport import build_transport
from loom.storage import SqliteStorageBackend
from loom.tools.mcp import WORKSPACE_TOKEN, McpServer
from loom_devloop import native

from .test_core_run import Script, call
from .test_devloop_files import FIXTURE, NATIVE, needs_server
from .test_devloop_native import git, rig, template  # noqa: F401  (fixtures: a small repository, the stand-in sandbox and `uv`)
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

pytestmark = pytest.mark.filterwarnings("ignore::loom.contracts.UnusedMeasureWarning")  # (the bundle's `task` is read in the prompt)

SRC = Path(__file__).resolve().parent.parent / "src"
METHODS = ["list_directory", "search_files", "read_text_file", "edit_file", "write_file", "create_directory", "run_tests"]
TEST_BODY = 'def test_demo():\n    from pathlib import Path\n    assert (Path(__file__).parent.parent / "src" / "demo.py").read_text() == "VALUE = 2\\n"\n'


def turn(*calls: dict, saying: str = "working", covers: tuple[str, ...] = (), broke: str = "not yet") -> str:
    """One scripted reply: the calls, and the report the bundle's `output_schema` requires of every reply."""
    report = {"message": saying, "covers": list(covers), "mutation": broke}
    return json.dumps({"proposals": list(calls), "output": {"recommendation": saying, "rationale": "the task asks for it", **report}})


def settled(bundle, store: Path) -> list[tuple[str, str, dict | None]]:
    """Each proposal the ledger holds, oldest first, as its method, the last stage it reached and the result it recorded."""
    with SqliteStorageBackend(bundle, base_dir=store) as storage:
        rows = storage.query_audit()
        methods = {r.proposal_id: r.model_output["method"] for r in rows if r.model_output}
        last = {r.proposal_id: r for r in rows}
        return [(methods[pid], last[pid].checkpoint_stage.value, (last[pid].validation_result or {}).get("result")) for pid in methods]


# --- the bundle: capabilities only, no way to commit or push, the model in configuration ---------------------------------------------------


def test_the_bundle_is_small_and_gated():
    bundle = load_bundle(NATIVE)
    assert len(NATIVE.read_text().splitlines()) < 100  # the bundle files share a wall
    assert [c.method for c in bundle.capabilities] == METHODS
    assert {c.handler.partition(":")[0] for c in bundle.capabilities} == {"loom_devloop.native"}
    assert all(c.workspace and c.approval is ApprovalMode.auto and c.risk is not RiskTier.dangerous for c in bundle.capabilities)
    assert [c.method for c in bundle.capabilities if c.risk is RiskTier.read_only] == METHODS[:3]
    report = {name: (f.type.value, f.item_type.value if f.item_type else None, f.required) for name, f in bundle.output_schema.fields.items()}
    assert report == {"message": ("string", None, True), "covers": ("array", "string", True), "mutation": ("string", None, True)}  # what the dev loop reads
    green = bundle.measures["green"]
    assert green.default == 0  # a model reasons only while an objective stands failed: a measure without data would never ask it
    assert not [c for c in bundle.capabilities if any(word in f"{c.method} {c.handler}" for word in ("git", "commit", "push", "stage"))]


async def test_the_model_is_configuration():
    bundle = load_bundle(NATIVE)
    provider, model = bundle.inference.provider, bundle.inference.model
    assert provider and model and bundle.inference.endpoint is None  # a well-known service, reached by its name alone
    for path in (SRC / "loom_devloop" / "native.py", SRC / "loom" / "harness" / "native.py", SRC / "loom" / "core" / "run.py"):
        text = path.read_text().lower()
        assert provider.lower() not in text and model.lower() not in text, f"{path.name} names the bundle's provider or model"


    transport = build_transport(bundle.inference)  # (the key, when there is one, is read from <PROVIDER>_API_KEY, never from the bundle)
    try:
        assert isinstance(transport, HttpChatTransport) and transport.model == model  # a remote OpenAI-compatible service
    finally:
        await transport.aclose()


@pytest.fixture
def offered(monkeypatch):
    """The registry's check that the server offers each tool a capability binds starts a server per tool: made once, against the real
    server, by `tests/test_devloop_files.py`, and not again here."""
    monkeypatch.setattr(McpServer, "_require_offered", lambda self, tool: None)


@pytest.fixture
def stand_in(offered, monkeypatch):
    """The file tools bound as the bundle binds them, served by the stdlib fixture server's `files` mode (`tests/mcp_fixture_server.py`) in
    place of the reference server under Bun, a start of which costs ten times as much: what that server answers is
    `tests/test_devloop_files.py`'s, and this test is about what the harness, the driver and the gate make of any server's answers."""
    monkeypatch.setattr(native.files, "_command", lambda: (sys.executable, "-I", "-S", FIXTURE, "files", WORKSPACE_TOKEN))


# --- a task becomes a staged change ----------------------------------------------------------------------------------------------------------


async def test_a_task_becomes_a_staged_change(rig, stand_in, tmp_path):  # noqa: F811
    bundle = load_bundle(NATIVE)
    (rig.wt / "docs").mkdir()
    (rig.wt / "docs" / "big.txt").write_text("line of a large file\n" * 1500)  # 31500 characters: past what one result keeps
    git(rig.wt, "add", ".")
    git(rig.wt, "commit", "-q", "-m", "docs")
    head = git(rig.wt, "rev-parse", "HEAD")
    escape = call("write_file", path="../escape.txt", content="out")
    model = Script(
        turn(call("search_files", path=".", pattern="**/*.py"), escape),
        turn(call("read_text_file", path="src/demo.py"), call("read_text_file", path="docs/big.txt")),
        turn(
            call("edit_file", path="src/demo.py", edits=[{"oldText": "VALUE = 1", "newText": "VALUE = 2"}]),
            call("edit_file", path="tests/test_demo.py", edits=[{"oldText": "def test_demo():\n    assert True\n", "newText": TEST_BODY}]),
        ),
        turn(
            call("run_tests"), saying="Set VALUE to 2 in src/demo.py and made tests/test_demo.py check it",
            covers=("Make VALUE 2 in src/demo.py, tested",), broke="VALUE = 1 again; tests/test_demo.py::test_demo failed",
        ),
    )
    sessions = tmp_path / "sessions"
    got = await NativeHarness(bundle, store=sessions, transport=model).run(HarnessRun(task="Make VALUE 2 in src/demo.py, tested", workspace=rig.wt))

    prompts = ["\n".join(m.content for m in sent) for sent in model.calls]
    assert "Make VALUE 2 in src/demo.py, tested" in prompts[0] and "m.task = 'Make VALUE 2" in prompts[0]  # the task, in a measure and an observation
    assert "PathRefused" in prompts[1] and "outside the worktree" in prompts[1] and not (tmp_path / "escape.txt").exists()  # the model reads why it was refused
    assert "[cut: 31500 characters in all, the first 20000 kept]" in prompts[2] and "'truncated': True" in prompts[2]  # a large result is cut, and says so
    assert "'truncated': False" in prompts[2] and "VALUE = 1" in prompts[2]
    assert len(model.calls) == 4  # the covering tests passed, the objective stood, the model was not asked again

    assert sorted(git(rig.wt, "diff", "--cached", "--name-only").split()) == ["src/demo.py", "tests/test_demo.py"]  # staged, and only the change
    assert "-VALUE = 1" in got.change and "+VALUE = 2" in got.change and "docs/big.txt" not in got.change
    assert git(rig.wt, "rev-parse", "HEAD") == head and git(rig.wt, "remote").strip() == ""  # nothing committed or pushed
    report = json.loads(got.message)  # the final reply, as the dev loop's worker reads it
    assert report["message"] == "Set VALUE to 2 in src/demo.py and made tests/test_demo.py check it"
    assert (report["covers"], report["mutation"]) == (["Make VALUE 2 in src/demo.py, tested"], "VALUE = 1 again; tests/test_demo.py::test_demo failed")
    ledger = settled(bundle, sessions / got.session)
    assert [(method, stage) for method, stage, _ in ledger] == [
        ("search_files", "executed"), ("write_file", "failed"), ("read_text_file", "executed"), ("read_text_file", "executed"),
        ("edit_file", "executed"), ("edit_file", "executed"), ("run_tests", "executed"),
    ]  # every read, edit, search and test run is in the audit log; the refused one failed
    assert ledger[-1][2]["passed"] is True and ledger[-1][2]["tests"] == ["tests/test_demo.py"]
    assert (got.usage.report["calls"], got.usage.tokens.total_tokens) == (4, 60)


@pytest.fixture
def no_server(offered, monkeypatch):
    """The file tools bound as the bundle binds them, with no server behind them: a path outside the worktree is refused before one is called."""
    monkeypatch.setattr(native.files, "_command", lambda: ("no-server-is-started",))


async def test_the_task_outlives_the_window(rig, no_server, tmp_path):
    """The task is the first observation and the memory window forgets the oldest first: the `task` measure is what keeps it in the prompt."""
    bundle = load_bundle(NATIVE)
    window, per_turn = bundle.memory.hot, 8
    turns = window // per_turn + 2  # (the window counts observations, so many calls to a cycle fill it in few cycles)
    task = "Make VALUE 2 in src/demo.py, tested"
    model = Script(*(turn(*(call("read_text_file", path=f"../out-{t}-{i}.txt") for i in range(per_turn))) for t in range(turns)))
    harness = NativeHarness(bundle, store=tmp_path / "sessions", transport=model, max_cycles=turns)
    with pytest.raises(HarnessRunFailed, match=f"{turns} cycles were turned"):  # (no covering test is run: the goal never stands)
        await harness.run(HarnessRun(task=task, workspace=rig.wt))

    first, last = ("\n".join(m.content for m in sent) for sent in (model.calls[0], model.calls[-1]))
    assert len(model.calls) == turns and " task (inbox)" in first.partition("Recent context")[2]  # the first prompt has the task as an observation
    window_lines = [line for line in last.partition("Recent context")[2].splitlines() if line.startswith("- [")]
    assert len(window_lines) == window and not [line for line in window_lines if " task (inbox)" in line]  # the last has a full window, the task out of it
    assert f"m.task = {task!r}" in last  # and the task, in the measure

PROVIDER = yaml.safe_load(NATIVE.read_text())["inference"]["provider"]


@pytest.mark.real_inference
@needs_server
@pytest.mark.skipif(
    not os.environ.get(f"{PROVIDER.upper()}_API_KEY"),
    reason=f"real native-coder test: needs {PROVIDER.upper()}_API_KEY in the environment (the remote OpenAI-compatible service the bundle names); select with -m real_inference",
)
async def test_a_real_model_stages_a_change(rig, tmp_path):  # noqa: F811
    """The bundle's `inference` block alone names the service: the harness and the tools are the ones the scripted test ran."""
    bundle = load_bundle(NATIVE)
    harness = NativeHarness(bundle, store=tmp_path / "sessions")
    await harness.probe()
    task = "Add a function double(n) returning n * 2 to src/demo.py, and a test for it in tests/test_demo.py."
    got = await harness.run(HarnessRun(task=task, workspace=rig.wt))
    assert "+def double" in got.change and "tests/" in got.change  # the drive ends only when the covering tests pass
    assert got.usage is not None and got.usage.tokens.total_tokens
    assert [r for m, s, r in settled(bundle, tmp_path / "sessions" / got.session) if m == "run_tests"][-1]["passed"] is True
