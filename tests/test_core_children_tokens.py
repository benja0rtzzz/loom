"""The bearer tokens between a parent and its children (`api/tokens.py`): the CLI and the API keep them in one secret store, a reap revokes
the child's `parent` token, and a child that never starts leaves no token on either side. The real stores on disk and the real
supervisor; the runner is the recording double of `test_core_children.py`, so no process starts here."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import loom.core.__main__ as cli
from loom.api import tokens
from loom.core import Supervision
from loom.core.children import PARENT_CALLER, child_secrets, children_namespace, reply_caller
from loom.core.runner import RunnerError
from loom.secrets import DEFAULT_SECRETS_DIR, FileSecretBackend

from .children_support import child_bundle, parent_bundle, write_json
from .test_core_children import Rig, RecordingRunner
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


@pytest.fixture
def boss(tmp_path):
    """A parent with a push adapter and its own Agent API address, so its children get reply tokens; a persistent child, whose folder stays."""
    made: list[Rig] = []

    def build(runner) -> Rig:
        supervision = Supervision(base_dir=tmp_path / "conf", runner=runner, self_api="http://127.0.0.1:9")
        children = {"worker": {"bundle": "worker.json", "persistence": "persistent"}}
        made.append(Rig(tmp_path, children, runner=runner, supervision=supervision))
        return made[-1]

    yield build
    for r in made:
        r.storage.close()


def parent_callers(r: Rig) -> list[str]:
    return tokens.TokenCheck(r.supervisor._secrets, tokens.namespace_for(r.bundle.name)).callers()


def child_namespace(r: Rig, instance: str) -> str:
    kept = tokens.held(r.supervisor._secrets, children_namespace(r.bundle.name), instance)
    assert kept is not None, "the parent keeps the token it sends this child"
    return json.loads(kept)["namespace"]


def child_files(folder: Path) -> list[Path]:
    return [p for p in (folder / DEFAULT_SECRETS_DIR).rglob("*") if p.is_file()]


async def test_cli_and_api_share_secret_root(tmp_path, monkeypatch):
    conf, work = tmp_path / "conf", tmp_path / "work"
    (tmp_path / "store").mkdir()
    work.mkdir()
    write_json(conf / "worker.json", child_bundle(None))
    write_json(conf / "boss.json", parent_bundle(tmp_path / "store", {"worker": {"bundle": "worker.json"}}))
    monkeypatch.chdir(work)  # the API run from this folder: its default store is under here, not beside the bundle
    monkeypatch.setattr(cli, "_model_transport", lambda bundle, who: None)
    seen: dict = {}

    class Stop(Exception):
        pass

    async def capture(bundle, storage, registry, executor, **kwargs):
        seen["supervisor"] = kwargs["supervisor"]
        raise Stop

    monkeypatch.setattr(cli, "run_cycle", capture)
    with pytest.raises(Stop):
        await cli._run(str(conf / "boss.json"))

    seen["supervisor"]._secrets.put("vault://probe/key", "v")
    assert FileSecretBackend().resolve("vault://probe/key") == "v"  # the API's default store reads what the cycle wrote
    assert (work / DEFAULT_SECRETS_DIR / "probe" / "key").exists()


async def test_a_reap_revokes_child_parent_token(boss):
    r = boss(RecordingRunner())
    spawned = await r.supervisor.spawn("worker", tag="t")
    ns = child_namespace(r, spawned.instance)
    assert PARENT_CALLER in tokens.TokenCheck(child_secrets(spawned.store), ns).callers()
    assert reply_caller(spawned.instance) in parent_callers(r)

    await r.supervisor.reap(spawned.instance)

    assert spawned.store.exists()  # a persistent child's folder stays, so the check below reads a real store
    assert PARENT_CALLER not in tokens.TokenCheck(child_secrets(spawned.store), ns).callers()
    assert reply_caller(spawned.instance) not in parent_callers(r)


async def test_failed_start_leaves_no_token(boss):
    runner = RecordingRunner()
    r = boss(runner)

    async def fail(launch, *, workdir):
        raise RunnerError("child exited with code 1 before it answered /health")

    runner.start = fail
    with pytest.raises(RunnerError):
        await r.supervisor.spawn("worker", tag="t")

    [row] = r.storage.query_lineage()
    folder = Path(row.store)
    assert child_files(folder) == []  # the child's side: its `parent` token is gone
    assert reply_caller(row.instance) not in parent_callers(r)  # the parent's side: the token it accepts from this child
    assert tokens.held(r.supervisor._secrets, children_namespace(r.bundle.name), row.instance) is None
