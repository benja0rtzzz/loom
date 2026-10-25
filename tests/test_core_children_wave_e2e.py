"""Several children of one parent at a time, and a persistent child that comes back
(DESIGN.md §5; the dev loop's wave of two workers). What the policy tests prove at path level,
proven here in the children's own state: each child answers on its own Agent API over its own
store, the cap holds at the next one, and a `persistent` child resumed under its tag finds what
it kept. The rig is `tests/test_core_children_e2e.py`'s: it stops every child at teardown and
fails the test if one is left running.
"""

from __future__ import annotations

import pytest

from loom.core.children import ChildCapReached

from .children_support import QUIET, children_settled  # noqa: F401  (a fixture)
from .test_core_children_e2e import DETACHED, host, rig_factory  # noqa: F401  (a fixture is used by import)
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)

pytestmark = pytest.mark.usefixtures("children_settled")  # every child these tests start is gone, with its work, when each ends


async def _tasks(rig, row) -> list[dict]:
    """The records in the child's own store, read back over its own Agent API."""
    async with rig.supervisor._runner.client(row.handle, row.api) as child:
        return (await child.get("/observations", params={"select": ["type", "fields"]})).json()["rows"]


async def test_a_tagged_child_resumes_its_state(rig_factory):
    rig = rig_factory({"keeper": {"persistence": "persistent", **DETACHED}}, model_replies=[QUIET], parent_reply=None)

    first = await rig.supervisor.spawn("keeper", tag="desk")
    await rig.supervisor.hand_task(first.instance, "inbox", [{"job": "remember me"}])
    await rig.supervisor.reap(first.instance)
    assert not await rig.supervisor._runner.alive(rig.storage.get_lineage(first.instance).handle)  # the first child is over

    second = await rig.supervisor.spawn("keeper", tag="desk")

    assert second.instance != first.instance and second.store == first.store
    row = rig.storage.get_lineage(second.instance)
    assert [(r["type"], r["fields"]) for r in await _tasks(rig, row)] == [("task", {"job": "remember me"})]  # its own state, kept


async def test_two_children_and_a_cap_of_two(rig_factory):
    rig = rig_factory({"worker": DETACHED}, model_replies=[QUIET], parent_reply=None, max_children=2)

    first = await rig.supervisor.spawn("worker")
    second = await rig.supervisor.spawn("worker")
    rows = [rig.storage.get_lineage(c.instance) for c in (first, second)]

    assert len({r.handle for r in rows}) == 2 and all([await rig.supervisor._runner.alive(r.handle) for r in rows])  # two children, both up
    assert len({r.api for r in rows}) == 2 and len({r.store for r in rows}) == 2  # each its own API and its own store

    await rig.supervisor.hand_task(first.instance, "inbox", [{"job": "for the first"}])
    await rig.supervisor.hand_task(second.instance, "inbox", [{"job": "for the second"}])
    assert [r["fields"] for r in await _tasks(rig, rows[0])] == [{"job": "for the first"}]
    assert [r["fields"] for r in await _tasks(rig, rows[1])] == [{"job": "for the second"}]  # no task crossed over

    with pytest.raises(ChildCapReached, match="2 of 2 children are live"):
        await rig.supervisor.spawn("worker")  # a third has no place while both live
    assert len(rig.storage.query_lineage()) == 2

    await rig.supervisor.reap(first.instance)
    await rig.supervisor.spawn("worker")  # and one frees as soon as a child is reaped
