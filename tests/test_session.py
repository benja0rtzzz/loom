"""`inference.session: keep`: a coding-agent model keeps one session across a bundle's cycles.

The config refuses every provider but the two coding-agent CLIs at load, and every payload policy that keeps no
model text. Cycles run over a stand-in CLI (`Keeper`) that names its sessions: the first begins one, each later
cycle resumes the agent's own last, sends only what is new or changed since it last replied (a polled source
re-reads its records every cycle), and every call's ledger row records the session it used. A session the CLI
lost, one that failed twice running, or one begun under another bundle revision is replaced with the whole context,
a timeout keeps the id, a restart, a compaction or the ledger's archival changes nothing, and a child's store never
shares its parent's. The CLIs themselves are `tests/test_session_cli.py`'s; the one real run of the claude CLI is last.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from pydantic import ValidationError

from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.config import load_bundle
from loom.contracts import (
    AdapterConfig, AuditConfig, Envelope, InferenceConfig, NormalizeMode, NormalizeSpec, OnConflict, OnFull, Principal,
    PrincipalKind, RetentionSpec, RollingWindowMemory, SessionMode, StorageConfig, TieredMemory, TriggerMode, TriggerSpec,
)
from loom.contracts.bundle import _SESSION_PROVIDERS
from loom.core.history import audit_event
from loom.core.loop import run_cycle
from loom.core.session import arrivals, outlived
from loom.errors import BundleInvalid
from loom.inference import ChatTransport, ClaudeCliTransport, CodexCliTransport, Completion, HttpChatTransport, Role
from loom.inference import MlxChatTransport, SessionLost, SessionRef, TransportError
from loom.inference.transport import CLAUDE_PROVIDER, CODEX_PROVIDER
from loom.storage import KeptSession, SqliteStorageBackend, sqlite_backend
from loom.storage.backend import session_after

from .support import make_bundle, wire
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

T0 = datetime(2026, 7, 26, 12, 0, tzinfo=timezone.utc)
ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)
REPLY = json.dumps({"proposals": [], "output": {"recommendation": "r", "rationale": "x"}})


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def kept(name: str = "keeper", provider: str = "claude-cli", session: str = "keep", **fields):
    """A bundle off target while any `x` is logged, reasoning through `provider`."""
    return make_bundle(
        name,
        objectives={"quiet": "m.count_x == 0"},
        measures={"count_x": {"aggregation": "count", "filter": "type == 'x'", "default": 0}},
        inference=InferenceConfig(provider=provider, model="m", location="remote", session=session),
        **fields,
    )


def arrive(storage, id: str, tag: str, when: datetime, cycle: str | None = None, *, seen: datetime | None = None) -> None:
    """A record of event time `when`, written (as a fetch writes it) at `seen`, by the cycle `cycle`."""
    storage.write_envelope(
        Envelope(id=id, source="src", type="x", timestamp=when, ingested_at=seen or when, fields={"tag": tag}),
        OnConflict.update, cycle_id=cycle,
    )


class Poll:
    """A polled source: each fetch yields all of its records, stamped as read at `stamp`, as an adapter's gate stamps them."""

    def __init__(self) -> None:
        self.records: dict[str, tuple[str, datetime]] = {}  # id -> (tag, event time)
        self.stamp = T0
        self.config = AdapterConfig(
            name="poll", trigger=TriggerSpec(mode=TriggerMode.poll),
            normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="x"), options={"path": "unused"},
        )

    async def fetch(self):
        for id, (tag, when) in self.records.items():
            yield Envelope(id=id, source="poll", type="x", timestamp=when, ingested_at=self.stamp, fields={"tag": tag})


class Keeper(ChatTransport):
    """A coding-agent CLI's stand-in: it names its sessions (s1, s2, ...), replays its script (a text, a
    `(text, session it names)` or an error to raise; `REPLY` once spent) and records every call."""

    keeps_sessions = True

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[tuple[list, SessionRef | None]] = []
        self.begun = 0

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append((list(messages), session))
        step = self.script.pop(0) if self.script else REPLY
        if isinstance(step, Exception):
            raise step
        text, named = step if isinstance(step, tuple) else (step, None)
        if named is None and session is not None:
            if session.id is None:
                self.begun += 1
            named = session.id or f"s{self.begun}"
        return Completion(text=text, session=named)

    def user(self, call: int) -> str:
        return next(m.content for m in self.calls[call][0] if m.role is Role.user)


async def cycle(world, transport, minute: int, cycle_id: str | None = None, *, adapters=()):
    bundle, storage, registry, executor = world
    return await run_cycle(
        bundle, storage, registry, executor, actor=ACTOR, transport=transport, now=at(minute), cycle_id=cycle_id,
        adapters=list(adapters),
    )


async def attempt(world, transport, minute: int) -> None:
    """A cycle whose model call may fail: the cycle raises the transport's error, and the next one carries on."""
    try:
        await cycle(world, transport, minute)
    except TransportError:
        pass


@pytest.fixture
def world(tmp_path):
    bundle = kept()
    storage, registry, executor = wire(tmp_path, bundle)
    arrive(storage, "a", "alpha", at(-20))
    arrive(storage, "b", "bravo", at(-10))
    yield bundle, storage, registry, executor
    storage.close()


def rows(storage) -> list[AuditEntry]:
    return [r for r in storage.query_audit() if r.checkpoint_stage is CheckpointStage.inferred]


# --- the config: only a coding agent keeps a session -------------------------------------------------------------------------


def test_sessions_default_to_fresh():
    assert InferenceConfig(provider="claude-cli", model="m", location="remote").session is SessionMode.fresh


@pytest.mark.parametrize("provider", ["claude-cli", "codex-cli"])
def test_a_coding_agent_may_keep(provider):
    config = InferenceConfig(provider=provider, model="m", location="remote", session="keep")
    assert config.session is SessionMode.keep


@pytest.mark.parametrize("provider, extra", [
    ("openai", {}), ("openrouter", {}), ("local", {"location": "local"}), ("mlx", {"location": "local"}), ("host", {}),
])
def test_no_other_provider_may_keep(provider, extra):
    with pytest.raises(ValidationError, match=f"provider '{provider}' keeps no session"):
        InferenceConfig(provider=provider, model="m", **{"location": "remote", **extra}, session="keep")


def test_the_bundle_is_refused_at_load(tmp_path):
    raw = {
        "name": "refused", "schema_version": "v1", "goal": {"objectives": {"o": "1 == 1"}},
        "behavior": {"directive": "d"}, "inference": {"provider": "openai", "model": "m", "session": "keep"},
    }
    path = tmp_path / "bundle.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(BundleInvalid, match="provider 'openai' keeps no session"):
        load_bundle(path)


LEAN = AuditConfig(payloads="lean")
NO_OUTPUT = AuditConfig(payloads="custom", keep=["context_ref"])


@pytest.mark.parametrize("audit", [LEAN, NO_OUTPUT], ids=["lean", "custom-without-output"])
def test_keep_needs_stored_model_text(audit):
    with pytest.raises(ValidationError, match="keeps no model text"):  # the coding agent stores the conversation outside Loom
        kept(audit=audit)


@pytest.mark.parametrize("audit", [AuditConfig(), AuditConfig(payloads="custom", keep=["model_output"])], ids=["full", "custom-with-output"])
def test_keep_with_model_text_loads(audit):
    assert kept(audit=audit).inference.session is SessionMode.keep


def test_fresh_loads_with_lean_payloads():
    assert kept(session="fresh", audit=LEAN).audit.payloads.value == "lean"  # only a kept session is refused


def test_a_lean_bundle_is_refused_at_load(tmp_path):
    raw = {
        "name": "lean-keeper", "schema_version": "v1", "goal": {"objectives": {"o": "1 == 1"}}, "behavior": {"directive": "d"},
        "inference": {"provider": "claude-cli", "model": "m", "session": "keep"}, "audit": {"payloads": "lean"},
    }
    path = tmp_path / "bundle.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(BundleInvalid, match="keeps no model text"):
        load_bundle(path)


def test_providers_match_the_transports():
    assert _SESSION_PROVIDERS == {CODEX_PROVIDER, CLAUDE_PROVIDER}
    assert ClaudeCliTransport.keeps_sessions and CodexCliTransport.keeps_sessions
    assert not HttpChatTransport.keeps_sessions and not MlxChatTransport.keeps_sessions


async def test_a_stateless_transport_is_refused(world):
    class Stateless(ChatTransport):
        async def complete(self, messages, *, temperature=None, max_tokens=None):
            raise AssertionError("never called")

    with pytest.raises(ValueError, match="Stateless\\) keeps no session"):
        await cycle(world, Stateless(), 1)


# --- fresh is the stateless call it always was -------------------------------------------------------------------------------


async def test_fresh_passes_no_session(tmp_path):
    bundle = kept(session="fresh")
    storage, registry, executor = wire(tmp_path, bundle)
    arrive(storage, "a", "alpha", at(-5))

    class Stateless(ChatTransport):
        calls = 0

        async def complete(self, messages, *, temperature=None, max_tokens=None):  # takes no `session` at all
            Stateless.calls += 1
            return Completion(text=REPLY)

    for minute in (1, 2):
        await run_cycle(bundle, storage, registry, executor, actor=ACTOR, transport=Stateless(), now=at(minute))
    assert Stateless.calls == 2 and {r.gen_ai_conversation_id for r in rows(storage)} == {None}
    assert storage.kept_session() is None
    storage.close()


# --- keep: begin, resume, send only what is new, log the session -----------------------------------------------------------


async def test_the_first_cycle_begins_a_session(world):
    keeper = Keeper()
    await cycle(world, keeper, 1)
    [(messages, session)] = keeper.calls
    assert session == SessionRef(id=None)
    assert "alpha" in keeper.user(0) and "bravo" in keeper.user(0)  # the whole context, memory block included
    assert [r.gen_ai_conversation_id for r in rows(world[1])] == ["s1"]


async def test_each_later_cycle_resumes_it(world):
    keeper = Keeper()
    for minute in (1, 2, 3):
        await cycle(world, keeper, minute)
    assert [session for _, session in keeper.calls] == [SessionRef(), SessionRef(id="s1"), SessionRef(id="s1")]
    assert [r.gen_ai_conversation_id for r in rows(world[1])] == ["s1", "s1", "s1"]
    assert keeper.begun == 1
    now = world[1].kept_session()
    assert (now.id, now.replied_at) == ("s1", at(3))


async def test_a_resume_sends_only_what_arrived(world):
    keeper = Keeper()
    _, storage, *_ = world
    await cycle(world, keeper, 1, cycle_id="c1")
    arrive(storage, "ran-in-c1", "charlie", at(3), cycle="c1")  # ingested by the cycle the session replied to: already told
    arrive(storage, "late", "delta", at(5))
    arrive(storage, "later", "echo", at(6))
    await cycle(world, keeper, 2)

    sent = keeper.user(1)
    assert "delta" in sent and "echo" in sent  # what arrived since
    assert not any(tag in sent for tag in ("alpha", "bravo", "charlie"))  # what the session already holds
    assert "m.count_x = 5" in sent and "quiet" in sent  # the current measures and objectives, always
    assert "New since your last reply" in sent and "Recent context" not in sent
    assert "alpha" in keeper.user(0) and "m.count_x = 2" in keeper.user(0)


async def test_a_quiet_resume_says_so(world):
    keeper = Keeper()
    await cycle(world, keeper, 1)
    await cycle(world, keeper, 2)
    assert "nothing new has arrived" in keeper.user(1) and "alpha" not in keeper.user(1)


async def test_the_delta_lines_are_the_policys(world):
    from loom.core.session import arrivals
    from loom.memory.policies import assemble

    bundle, storage, *_ = world
    await cycle(world, Keeper(), 1)
    arrive(storage, "late", "delta", at(5))
    [line] = arrivals(bundle, storage, storage.kept_session())
    assert line in assemble(bundle, storage)  # one line format, however it is reached


async def test_a_retry_sends_the_correction(world):
    keeper = Keeper("not json at all")
    await cycle(world, keeper, 1)
    (first, begun), (retry, resumed) = keeper.calls
    assert begun == SessionRef() and resumed == SessionRef(id="s1")
    assert [m.role for m in retry] == [Role.system, Role.system, Role.user]  # the system turns and the correction
    assert "failed validation" in retry[-1].content and "alpha" not in retry[-1].content
    assert [r.gen_ai_conversation_id for r in rows(world[1])] == ["s1", "s1"]


def build(tmp_path, **fields):
    """A world over a store of its own, for a test that needs a bundle of its own."""
    bundle = kept(**fields)
    return (bundle, *wire(tmp_path, bundle))


async def test_a_polled_record_is_news_once(tmp_path):
    """A polled source yields every record each cycle and the fetch rewrites each row's `ingested_at` and cycle, so a resumed cycle
    must tell news by the content: a record read again unchanged is not sent, a new one and a changed one are, once."""
    world, keeper, poll = build(tmp_path), Keeper(), Poll()
    poll.records = {"a": ("alpha", at(-20)), "b": ("bravo", at(-10))}

    async def turn(minute: int) -> str:
        poll.stamp = at(minute) + timedelta(seconds=5)  # read a moment after the cycle clock, as a fetch is
        await cycle(world, keeper, minute, f"c{minute}", adapters=[poll])
        return keeper.user(len(keeper.calls) - 1)

    assert "alpha" in await turn(1) and "bravo" in keeper.user(0)  # the first prompt holds the whole context
    poll.records["c"] = ("charlie", at(1) + timedelta(seconds=30))
    sent = await turn(2)
    assert "charlie" in sent and not any(tag in sent for tag in ("alpha", "bravo"))  # new: sent; read again unchanged: not
    assert world[1].get_envelope("poll", "a").ingested_at == at(2) + timedelta(seconds=5)  # (the fetch did rewrite it)
    poll.records["b"] = ("bravo-2", at(-10))
    sent = await turn(3)
    assert "bravo-2" in sent and not any(tag in sent for tag in ("alpha", "charlie"))  # changed: sent, once
    assert "nothing new has arrived" in await turn(4)


async def test_the_delta_obeys_the_budget(tmp_path):
    world, keeper = build(tmp_path, memory=TieredMemory(token_budget=20)), Keeper()  # room for one line of the delta
    arrive(world[1], "a", "alpha", at(-20))
    await cycle(world, keeper, 1)
    arrive(world[1], "late", "delta", at(5))
    arrive(world[1], "later", "echo", at(6))
    await cycle(world, keeper, 2)
    assert "echo" in keeper.user(1) and "delta" not in keeper.user(1)  # the newest line fits, the line cut for the budget is not sent


async def test_a_zero_window_sends_no_arrivals(tmp_path):
    world, keeper = build(tmp_path, memory=TieredMemory(hot=0)), Keeper()
    arrive(world[1], "a", "alpha", at(-20))  # (off target, so the cycle reasons, though no memory is shown)
    await cycle(world, keeper, 1)
    arrive(world[1], "late", "delta", at(5))
    await cycle(world, keeper, 2)
    assert "nothing new has arrived" in keeper.user(1) and "delta" not in keeper.user(1)


async def test_a_rolling_window_is_the_policys(tmp_path):
    world, keeper = build(tmp_path, memory=RollingWindowMemory(policy="rolling_window", window=2)), Keeper()
    arrive(world[1], "a", "alpha", at(-20))
    await cycle(world, keeper, 1)
    for n, tag in enumerate(("delta", "echo", "foxtrot"), start=5):
        arrive(world[1], tag, tag, at(n))
    await cycle(world, keeper, 2)
    sent = keeper.user(1)
    assert "foxtrot" in sent and "echo" in sent and "delta" not in sent  # the window holds two
    assert "(memory: rolling_window)" in sent


# --- the tricky cases ------------------------------------------------------------------------------------------------------------


async def test_a_lost_session_is_replaced(world):
    _, storage, *_ = world
    keeper = Keeper(REPLY, SessionLost("gone", session="s1"))
    await cycle(world, keeper, 1)
    arrive(storage, "late", "delta", at(5))
    result = await cycle(world, keeper, 2)  # the cycle still completes

    assert result.reasoned and result.emission is not None
    (_, begun), (_, tried), (replacement, again) = keeper.calls
    assert tried == SessionRef(id="s1") and again == SessionRef(id=None)  # resumed, found gone, begun anew
    assert "alpha" in next(m.content for m in replacement if m.role is Role.user)  # with the whole context
    first, lost, new = rows(storage)
    assert (lost.outcome, lost.gen_ai_conversation_id) == (LedgerOutcome.transport_error, "s1")
    assert lost.validation_result["session_lost"] is True
    assert (new.outcome, new.gen_ai_conversation_id) == (LedgerOutcome.success, "s2")
    assert new.validation_result == {"replaces_session": "s1"}

    await cycle(world, keeper, 3)
    assert keeper.calls[3][1] == SessionRef(id="s2") and storage.kept_session().id == "s2"  # the lost one is dead


async def test_a_lost_session_stays_dead(world):
    _, storage, *_ = world
    await cycle(world, Keeper(), 1)
    broken = Keeper(SessionLost("gone", session="s1"), TransportError("down"))
    with pytest.raises(TransportError, match="down"):  # the replacement fails too, naming no session
        await cycle(world, broken, 2)
    assert storage.kept_session() is None  # s1's earlier replies do not bring it back


async def test_a_timeout_keeps_the_session(world):
    _, storage, *_ = world
    keeper = Keeper(REPLY, TransportError("exceeded 600s", session="s1"))
    await cycle(world, keeper, 1)
    arrive(storage, "late", "delta", at(5))
    with pytest.raises(TransportError, match="exceeded"):
        await cycle(world, keeper, 2)
    assert [r.outcome for r in rows(storage)] == [LedgerOutcome.success, LedgerOutcome.transport_error]
    assert [r.gen_ai_conversation_id for r in rows(storage)] == ["s1", "s1"]

    await cycle(world, keeper, 3)
    assert keeper.calls[2][1] == SessionRef(id="s1") and "delta" in keeper.user(2)


async def test_an_unanswered_session_gets_all(world):
    _, storage, *_ = world
    keeper = Keeper(TransportError("exceeded 600s", session="s1"))
    with pytest.raises(TransportError):
        await cycle(world, keeper, 1)
    await cycle(world, keeper, 2)
    assert keeper.calls[1][1] == SessionRef(id="s1")  # it may exist: resumed, and it has been told nothing
    assert "alpha" in keeper.user(1)  # so the whole context goes


async def test_a_compacted_session_carries_on(world):
    keeper = Keeper(REPLY, (REPLY, "s1-compacted"))
    for minute in (1, 2, 3):
        await cycle(world, keeper, minute)
    assert [session.id for _, session in keeper.calls] == [None, "s1", "s1-compacted"]  # the id it names is the one resumed


async def test_a_restart_resumes_the_session(tmp_path):
    bundle = kept()
    first = wire(tmp_path, bundle)
    arrive(first[0], "a", "alpha", at(-5))
    await cycle((bundle, *first), Keeper(), 1)
    first[0].close()

    again = wire(tmp_path, bundle)  # a new process: a new store handle, registry and transport
    keeper = Keeper()
    await cycle((bundle, *again), keeper, 2)
    assert keeper.calls[0][1] == SessionRef(id="s1")  # the first store handle is gone; the ledger on disk is not
    again[0].close()


async def test_a_childs_store_shares_nothing(tmp_path):
    parent, child = kept("parent"), kept("child")
    stores = {b.name: wire(tmp_path / b.name, b) for b in (parent, child)}
    for b in (parent, child):
        arrive(stores[b.name][0], "a", "alpha", at(-5))
    parent_keeper, child_keeper = Keeper(), Keeper()
    await cycle((parent, *stores["parent"]), parent_keeper, 1)
    await cycle((child, *stores["child"]), child_keeper, 1)
    await cycle((parent, *stores["parent"]), parent_keeper, 2)

    assert child_keeper.calls[0][1] == SessionRef(id=None)  # the child begins its own
    assert [s for _, s in parent_keeper.calls] == [SessionRef(), SessionRef(id="s1")]
    assert child_keeper.begun == 1 and stores["child"][0].kept_session().id == "s1"
    assert len(rows(stores["child"][0])) == 1  # nothing of the parent's calls is in its log
    for store in stores.values():
        store[0].close()


async def test_a_refused_begin_is_not_retried(world):
    keeper = Keeper(SessionLost("gone"))
    with pytest.raises(SessionLost):  # a session begun just now cannot be gone: the refusal stands
        await cycle(world, keeper, 1)
    assert len(keeper.calls) == 1 and world[1].kept_session() is None


async def test_a_new_revision_begins_a_session(world):
    keeper = Keeper()
    await cycle(world, keeper, 1)
    revised = (kept(directive="a changed directive"), *world[1:])  # (a thread that is resumed never sees a changed directive)
    assert revised[0].revision != world[0].revision
    await cycle(revised, keeper, 2)

    assert [session for _, session in keeper.calls] == [SessionRef(), SessionRef()]  # begun anew, not resumed
    assert "alpha" in keeper.user(1) and any("a changed directive" in m.content for m in keeper.calls[1][0])  # the whole context
    _, second = rows(world[1])
    assert (second.gen_ai_conversation_id, second.validation_result) == ("s2", {"replaces_session": "s1"})
    await cycle(revised, keeper, 3)
    assert keeper.calls[2][1] == SessionRef(id="s2")  # and it belongs to the new revision


def test_a_session_no_cycle_vouches_for(ledger):
    call_row(ledger, "s", cycle_id="never-recorded")
    assert outlived(kept(), ledger, ledger.kept_session())  # no cycle record names a revision for it: it is not resumed


async def test_a_session_of_no_cycle_is_replaced(world):
    await cycle(world, Keeper(), 1)  # (a cycle record exists, but not for the call below)
    call_row(world[1], "other", cycle_id=None)
    assert outlived(world[0], world[1], world[1].kept_session())


async def test_two_failed_calls_replace_a_session(world):
    _, storage, *_ = world
    down = TransportError("down", session="s1")
    keeper = Keeper(REPLY, down, down)
    await cycle(world, keeper, 1)
    await attempt(world, keeper, 2)
    assert storage.kept_session().failures == 1
    await attempt(world, keeper, 3)  # one failure is not enough: this one resumed it, and failed too
    assert keeper.calls[2][1] == SessionRef(id="s1") and storage.kept_session().failures == 2

    await cycle(world, keeper, 4)
    assert keeper.calls[3][1] == SessionRef(id=None) and "alpha" in keeper.user(3)  # replaced: begun anew with the whole context
    *_, last = rows(storage)
    assert (last.gen_ai_conversation_id, last.validation_result) == ("s2", {"replaces_session": "s1"})
    await cycle(world, keeper, 5)
    assert keeper.calls[4][1] == SessionRef(id="s2")


async def test_a_good_reply_ends_a_run_of_failures(world):
    keeper = Keeper(REPLY, TransportError("down", session="s1"), REPLY, TransportError("down", session="s1"))
    for minute in (1, 2, 3, 4):
        await attempt(world, keeper, minute)
    await cycle(world, keeper, 5)
    assert [session.id for _, session in keeper.calls] == [None, "s1", "s1", "s1", "s1"]  # never two in a row: never replaced


async def test_invalid_replies_replace_a_session(world):
    bundle, storage, *_ = world
    calls = 1 + bundle.output_schema.max_retries  # a cycle asks again after an invalid reply, up to this many calls
    keeper = Keeper(REPLY, *["not json at all"] * calls)
    await cycle(world, keeper, 1)
    await cycle(world, keeper, 2)  # (parked errored: the cycle itself does not raise)
    assert storage.kept_session().failures == calls
    await cycle(world, keeper, 3)
    assert keeper.calls[-1][1] == SessionRef(id=None)


async def test_archival_keeps_the_session(tmp_path, monkeypatch):
    cap = 490_000
    world = build(tmp_path, storage=StorageConfig(retention=RetentionSpec(max_bytes=cap, on_full=OnFull.compact)))
    _, storage, *_ = world
    arrive(storage, "a", "alpha", at(-20))
    keeper = Keeper()
    await cycle(world, keeper, 1, "c1")

    later = at(3 * 24 * 60)  # three days on, the call row is outside the limits window: settled
    level = {"bytes": cap}  # the store is at its cap until the ledger's settled rows are archived
    monkeypatch.setattr(storage, "_disk_bytes", lambda: level["bytes"])
    archive = storage._archive_audit

    def archived(now):
        archive(now)
        level["bytes"] = 0

    monkeypatch.setattr(storage, "_archive_audit", archived)
    storage.write_envelope(Envelope(id="n", source="src", type="x", timestamp=later, ingested_at=later), OnConflict.update, now=later)
    assert len(list(tmp_path.glob("*.audit-archive.*.jsonl.gz"))) == 1 and rows(storage) == []  # its rows left the ledger
    assert storage.kept_session().id == "s1"  # the session did not

    await cycle(world, keeper, 3 * 24 * 60 + 1, "c2")
    assert keeper.calls[1][1] == SessionRef(id="s1") and len(keeper.calls) == 2  # resumed, not begun anew unnoted


# --- the store: what kept_session reads, and what a record says of its change --------------------------------------------------------


def call_row(storage, session, outcome=LedgerOutcome.success, *, lost=False, minute=0, cycle_id="c") -> None:
    storage.write_audit(AuditEntry(
        proposal_id=f"call-{storage.latest_audit_id()}", timestamp=at(minute), checkpoint_stage=CheckpointStage.inferred,
        outcome=outcome, cycle_id=cycle_id, gen_ai_conversation_id=session,
        validation_result={"session_lost": True} if lost else None,
    ))


@pytest.fixture
def ledger(tmp_path):
    storage = SqliteStorageBackend(kept(), base_dir=tmp_path)
    yield storage
    storage.close()


def test_a_ledger_without_calls_keeps_none(ledger):
    assert ledger.kept_session() is None
    call_row(ledger, None)  # a stateless call names none
    assert ledger.kept_session() is None


def test_only_a_call_row_names_a_session():
    here = KeptSession("s", None, None, None, 0)
    proposal = AuditEntry(proposal_id="p", checkpoint_stage=CheckpointStage.proposed, gen_ai_conversation_id="t")
    stateless = AuditEntry(proposal_id="c", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
    assert session_after(None, proposal) is None and session_after(here, proposal) is here and session_after(here, stateless) is here


def test_a_record_pushed_outside_a_cycle(ledger):
    call_row(ledger, "s", minute=1, cycle_id=None)  # the session replied in a cycle that left no id
    arrive(ledger, "p", "pushed", at(5))  # and a record arrived with none either (pushed to the API between cycles)
    [line] = arrivals(kept(), ledger, ledger.kept_session())
    assert "pushed" in line


def test_the_newest_session_wins(ledger):
    call_row(ledger, "old", minute=1, cycle_id="c1")
    call_row(ledger, "new", minute=2, cycle_id="c2")
    call_row(ledger, "new", LedgerOutcome.transport_error, minute=3, cycle_id="c3")
    assert ledger.kept_session() == KeptSession("new", at(2), "c2", "c3", 1)  # replied_at is its last reply, not its last try


def test_an_invalid_reply_is_a_reply(ledger):
    call_row(ledger, "s", LedgerOutcome.invalid, minute=4, cycle_id="c4")
    assert ledger.kept_session() == KeptSession("s", at(4), "c4", "c4", 1)  # (and a failed call)


def test_a_session_never_answered(ledger):
    call_row(ledger, "s", LedgerOutcome.transport_error, minute=1)
    assert ledger.kept_session() == KeptSession("s", None, None, "c", 1)


def test_failures_count_a_run(ledger):
    for outcome in (LedgerOutcome.transport_error, LedgerOutcome.invalid, LedgerOutcome.transport_error):
        call_row(ledger, "s", outcome)
    assert ledger.kept_session().failures == 3
    call_row(ledger, "s")
    assert ledger.kept_session().failures == 0
    call_row(ledger, "s", LedgerOutcome.transport_error)
    assert ledger.kept_session().failures == 1


def test_a_lost_session_is_gone(ledger):
    call_row(ledger, "a", minute=1)
    call_row(ledger, "b", minute=2)
    call_row(ledger, "a", LedgerOutcome.transport_error, lost=True, minute=3)
    assert ledger.kept_session().id == "b"  # (a was not the kept session)
    call_row(ledger, "b", LedgerOutcome.transport_error, lost=True, minute=4)
    assert ledger.kept_session() is None  # and it does not fall back to an older one


def test_the_session_is_no_ledger_read(ledger, monkeypatch):
    call_row(ledger, "s", minute=1, cycle_id="c-early")
    for n in range(300):  # a long ledger, none of whose rows name a session
        ledger.write_audit(AuditEntry(proposal_id=f"p{n}", checkpoint_stage=CheckpointStage.proposed))

    def read(*args, **kwargs):
        raise AssertionError("the ledger was read")

    monkeypatch.setattr(ledger, "query_audit", read)
    monkeypatch.setattr(ledger, "latest_audit_id", read)
    assert ledger.kept_session() == KeptSession("s", at(1), "c-early", "c-early", 0)  # a row of its own: one read, however long the ledger


def test_a_failed_write_keeps_the_session(ledger):
    call_row(ledger, "s", minute=1)
    entry = AuditEntry(
        proposal_id="call-x", timestamp=at(2), checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success,
        cycle_id="c2", gen_ai_conversation_id="t",
    )
    with pytest.raises(Exception):
        ledger.write_model_call(entry, prompt=[object()], answer="a")  # (not JSON: the transcript insert fails)
    assert ledger.kept_session().id == "s" and [e.proposal_id for e in ledger.query_audit()] == ["call-None"]  # neither the row nor its session


def test_a_v9_store_gains_the_column(tmp_path):
    bundle = kept()
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / f"{bundle.name}.sqlite3")
    conn.execute('ALTER TABLE audit_ledger DROP COLUMN "gen_ai.conversation.id"')
    conn.execute("INSERT INTO audit_ledger (proposal_id, timestamp, checkpoint_stage) VALUES ('old', '2026-01-01T00:00:00+00:00', 'proposed')")
    conn.execute("PRAGMA user_version = 9")
    conn.commit()
    conn.close()

    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION >= 10
    assert [r.gen_ai_conversation_id for r in storage.query_audit()] == [None]  # the old row reads, with no session
    call_row(storage, "s1")
    assert storage.kept_session().id == "s1"
    storage.close()


def test_a_v10_store_gains_the_changes(tmp_path):
    bundle = kept()
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / f"{bundle.name}.sqlite3")
    conn.execute("DROP TABLE kept_session")
    for column in ("changed_at", "changed_cycle"):
        conn.execute(f"ALTER TABLE observations DROP COLUMN {column}")
    conn.execute(
        "INSERT INTO observations (source, id, type, timestamp, ingested_at, fields, cycle_id) "
        "VALUES ('src', 'old', 'x', ?, ?, '{\"tag\": \"old\"}', 'c-old')", (at(-5).isoformat(), at(-4).isoformat()),
    )
    conn.execute("PRAGMA user_version = 10")
    conn.commit()
    conn.close()

    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    [old] = storage.query_changes(limit=5)  # a record from before the columns last changed when it was last written
    assert (old["changed_at"], old["changed_cycle"]) == (at(-4), "c-old")
    arrive(storage, "old", "old", at(-5), "c-new", seen=at(9))  # and read again unchanged, it still did
    [old] = storage.query_changes(limit=5)
    assert (old["changed_at"], old["changed_cycle"]) == (at(-4), "c-old")
    assert storage.kept_session() is None
    call_row(storage, "s1")
    assert storage.kept_session().id == "s1"
    storage.close()


def read_back(storage, id: str) -> dict:
    return next(r for r in storage.query_changes(limit=50) if r["fields"]["tag"].startswith(id))


def test_a_record_changes_with_its_content(ledger):
    arrive(ledger, "r", "r1", at(-9), "c1", seen=at(1))
    first = read_back(ledger, "r")
    assert (first["changed_at"], first["changed_cycle"]) == (at(1), "c1")  # new: changed now

    arrive(ledger, "r", "r1", at(-9), "c2", seen=at(2))  # read again, as a poll does, unchanged
    again = read_back(ledger, "r")
    assert (again["changed_at"], again["changed_cycle"]) == (at(1), "c1")
    assert ledger.get_envelope("src", "r").ingested_at == at(2)  # (the row itself was rewritten)

    arrive(ledger, "r", "r2", at(-9), "c3", seen=at(3))  # its fields changed
    assert (read_back(ledger, "r")["changed_at"], read_back(ledger, "r")["changed_cycle"]) == (at(3), "c3")
    arrive(ledger, "r", "r2", at(-8), "c4", seen=at(4))  # its event time changed
    assert read_back(ledger, "r")["changed_at"] == at(4)


def test_an_imputed_time_is_not_a_change(ledger):
    for minute, cycle_id in ((1, "c1"), (2, "c2")):  # no event time from the source: the arrival time stands in, and moves
        ledger.write_envelope(
            Envelope(id="i", source="src", type="x", timestamp=at(minute), ingested_at=at(minute), timestamp_imputed=True,
                     fields={"tag": "i"}), OnConflict.update, cycle_id=cycle_id,
        )
    assert (read_back(ledger, "i")["changed_at"], read_back(ledger, "i")["changed_cycle"]) == (at(1), "c1")
    ledger.write_envelope(
        Envelope(id="i", source="src", type="y", timestamp=at(3), ingested_at=at(3), timestamp_imputed=True, fields={"tag": "i"}),
        OnConflict.update, cycle_id="c3",
    )
    assert read_back(ledger, "i")["changed_at"] == at(3)  # its type changed


def test_changes_are_newest_first(ledger):
    for n in range(4):
        arrive(ledger, f"r{n}", f"r{n}", at(n), seen=at(10))
    assert [r["fields"]["tag"] for r in ledger.query_changes(limit=3)] == ["r3", "r2", "r1"]
    with pytest.raises(Exception, match="positive"):
        ledger.query_changes(limit=0)


def test_a_hand_made_row_reads_as_written(ledger):
    ledger._conn.execute(
        "INSERT INTO observations (source, id, type, timestamp, ingested_at, fields, cycle_id) VALUES ('src', 'h', 'x', ?, ?, '{\"tag\": \"h\"}', 'c9')",
        (at(0).isoformat(), at(7).isoformat()),
    )
    assert (read_back(ledger, "h")["changed_at"], read_back(ledger, "h")["changed_cycle"]) == (at(7), "c9")


def test_a_call_event_names_its_session(ledger):
    call_row(ledger, "s9")
    call_row(ledger, None)
    named, stateless = (audit_event(entry, ledger) for entry in ledger.query_audit())
    assert named[0] == stateless[0] == "model_call"
    assert (named[1]["gen_ai.conversation.id"], stateless[1]["gen_ai.conversation.id"]) == ("s9", None)  # /stream shows it


# --- the one real run of the claude CLI --------------------------------------------------------------------------------------------


@pytest.mark.real_inference
@pytest.mark.skipif(
    shutil.which("claude") is None,
    reason="real claude-cli session test: needs the `claude` binary on PATH, signed in; select with -m real_inference",
)
async def test_real_claude_resumes_its_session(tmp_path):
    """Two cycles through the real CLI: the second resumed the first's session, and only that session can know
    the codeword the first cycle's context carried and the second's did not."""
    bundle = kept(
        "real-keeper",
        directive="Reply with the JSON object asked for and nothing else. In `rationale` put the codeword you were first told.",
    )
    transport = ClaudeCliTransport(model="haiku")
    await transport.probe()
    storage, registry, executor = wire(tmp_path, bundle)
    arrive(storage, "first", "the codeword is VIOLET-OTTER", at(-5))

    await run_cycle(bundle, storage, registry, executor, actor=ACTOR, transport=transport, now=at(1))
    arrive(storage, "second", "a second reading, with no codeword", at(5))
    result = await run_cycle(bundle, storage, registry, executor, actor=ACTOR, transport=transport, now=at(6))

    first, second = rows(storage)
    assert first.gen_ai_conversation_id and first.gen_ai_conversation_id == second.gen_ai_conversation_id
    assert result.emission is not None and "VIOLET-OTTER" in result.emission.output["rationale"].upper()
    storage.close()
