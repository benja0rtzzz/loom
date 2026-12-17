"""The API server's own `main()` serving a parent that declares children (DESIGN.md §5, §12). The app it builds is served on a real
socket (the file's one Loom server); a cycle is started over `POST /cycles`, the parent's model (a real HTTP endpoint with canned
replies) asks its `spawn_worker` capability for a child, the child is an agent of its own inside the server's process over its own
store, and its report lands as an observation on the parent's push adapter, read back over `GET /observations`. A bad child refuses
the serve. Every wait is bounded; whatever children the served parent leaves are stopped and checked gone at teardown.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from loom.api import __main__ as api_main_module
from loom.api.__main__ import main as api_main
from loom.contracts import Bundle
from loom.core.compose import ChildBundleInvalid
from loom.storage import SqliteStorageBackend

from .children_support import REPORT, Host, child_bundle, left_running, model_app, parent_bundle, serving, until, write_json
from .support import issue_on_disk
from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

SPAWN = {
    "proposals": [{
        "method": "spawn_worker", "params": {"child": "worker", "task": [{"job": "t1"}]}, "rationale": "r",
    }],
    "output": {"recommendation": "spawn", "rationale": "r"},
}


@pytest.fixture(scope="module")
def host():
    with Host() as served:
        yield served


def serve(monkeypatch, conf: Path, port: int) -> tuple[object, list]:
    """The API server's `main()` for `conf`, its server not started: the app it would serve, and the commands it builds."""
    built, served = [], {}
    real = api_main_module.build_commands

    def build(bundle, storage, **more):
        built.append(real(bundle, storage, **more))
        return built[-1]

    monkeypatch.setattr(api_main_module, "build_commands", build)
    monkeypatch.setattr(api_main_module, "_serve", lambda app, *, host, port, stopping: served.update(app=app))
    assert api_main([str(conf), "--port", str(port)]) == 0
    return served["app"], built


def test_a_served_parent_hears_its_child(tmp_path, monkeypatch, host):
    with serving(model_app([SPAWN])) as parent_model, serving(model_app([REPORT])) as child_model:
        conf = tmp_path / "conf"
        (tmp_path / "store").mkdir()
        write_json(conf / "worker.json", child_bundle(child_model))
        children = {"worker": {"bundle": "worker.json", "on_parent_exit": "detach"}}
        data = parent_bundle(tmp_path / "store", children, parent_model)
        write_json(conf / "boss.json", data)
        bundle = Bundle.model_validate(data)
        SqliteStorageBackend(bundle).close()
        monkeypatch.chdir(tmp_path)  # the served API reads its callers' store from the working folder, as `python -m loom.api` does
        headers = issue_on_disk(bundle, tmp_path)
        app, built = serve(monkeypatch, conf / "boss.json", host.port)
        host.use(app)
        try:
            cycle = httpx.post(f"{host.url}/cycles", json={"key": "k1"}, headers=headers, timeout=90)

            assert cycle.status_code == 200 and cycle.json()["error"] is None, cycle.text
            results = lambda: httpx.get(  # noqa: E731
                f"{host.url}/observations", params={"select": ["source", "fields"], "filter": "type == 'result'"},
                headers=headers, timeout=10,
            ).json()["rows"]
            until(results, what="the child's report as an observation on the served parent")
            assert results()[0]["fields"] == {"task": "t1", "result": "done"}
            supervisor = built[0]._wiring["supervisor"]
            [row] = supervisor._store.query_lineage()
            assert row.alias == "worker" and row.reaped_at is None
            alive = asyncio.run_coroutine_threadsafe(supervisor._runner.alive(row.handle), host.loop).result(10)
            assert alive  # an agent of its own, started by the served API and running in it
            assert row.store != str(tmp_path / "store")  # over a store of its own
        finally:
            host.use(None)

            async def stop() -> list[str]:
                supervisor = built[0]._wiring["supervisor"]
                for open_row in supervisor._store.query_lineage(open_only=True):
                    await supervisor._runner.stop(open_row.handle)
                return await left_running(supervisor._runner)  # whatever the parent's rows did not name, and the work of it

            left = asyncio.run_coroutine_threadsafe(stop(), host.loop).result(30)
            built[0]._storage.close()
            assert left == [], f"left running in the served parent: {left}"


def test_a_bad_child_refuses_the_serve(tmp_path, monkeypatch):
    conf = tmp_path / "conf"
    (tmp_path / "store").mkdir()
    write_json(conf / "worker.json", child_bundle(None))
    children = {"worker": {"bundle": "worker.json", "deny": ["nuke"]}}
    write_json(conf / "boss.json", parent_bundle(tmp_path / "store", children))
    monkeypatch.setattr(api_main_module, "_serve", lambda *a, **k: pytest.fail("the server started although a child could not spawn"))

    with pytest.raises(ChildBundleInvalid, match=r"restricts capabilities \['nuke'\]"):
        api_main([str(conf / "boss.json"), "--port", "8765"])  # refused at load, before a server or a store

    assert not (tmp_path / "store" / "boss.sqlite3").exists()  # and no store was made for it
