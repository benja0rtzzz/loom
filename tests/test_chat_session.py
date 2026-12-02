"""A conversation's turns keep their own session (`inference.session: keep`, `core.chat`).

Each conversation begins one session on its first turn and resumes it on later turns, sending only what
it has not seen; a session the agent loses, or that is outlived, is replaced by the whole prompt, and the
replacement notes the one it replaced. A turn's rows fold into that conversation's session only: the
bundle's own session (a cycle's) is never read by a turn or moved by one. The stand-in CLI here names
its sessions as the coding-agent CLIs do, so a call's session is visible to the test.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.contracts import BehaviorSpec, InferenceConfig, Locality, SessionMode, StructuredOutputMode
from loom.contracts.action import Principal, PrincipalKind
from loom.core.chat import TurnLocks, take_turn
from loom.inference import ChatTransport, Completion, SessionLost, SessionRef
from loom.storage import SqliteStorageBackend, sqlite_backend

from .support import make_bundle, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
_LATER = datetime(2026, 11, 29, 12, 5, 0, tzinfo=timezone.utc)
_CUSTOMER = Principal(id="customer-1", kind=PrincipalKind.human, roles=[], authenticated=True)


def _keep_bundle(**fields):
    return make_bundle(
        "chat-session-test", objectives={"noop": "1 == 1"},
        behavior=BehaviorSpec(directive="a terse test agent"),
        inference=InferenceConfig(
            provider="claude-cli", model="m", location=Locality.remote, session=SessionMode.keep,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
        **fields,
    )


def _reply(answer: str) -> str:
    return json.dumps({"proposals": [], "output": {"reply": answer}})


class _Sessions(ChatTransport):
    """A coding-agent stand-in: a call with no session begins one, a call with one resumes it. A session
    in `lost` (or never begun) raises `SessionLost`. Each call is recorded as (the newest message's text,
    the session it was given, the session it answered in)."""

    keeps_sessions = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, SessionRef | None, str | None]] = []
        self.messages: list[list] = []
        self.begun: list[str] = []
        self.lost: set[str] = set()

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        newest = messages[-1].content
        self.messages.append(list(messages))
        if session is None or session.id is None:
            sid = f"sess-{len(self.begun) + 1}"
            self.begun.append(sid)
        else:
            if session.id in self.lost or session.id not in self.begun:
                self.calls.append((newest, session, None))
                raise SessionLost(f"session {session.id} is gone", session=session.id)
            sid = session.id
        self.calls.append((newest, session, sid))
        return Completion(text=_reply(f"answer to {newest}"), session=sid)


async def _turn(bundle, storage, registry, executor, transport, conversation_id, text):
    return await take_turn(
        bundle, storage, registry, executor,
        conversation_id=conversation_id, text=text, actor=_CUSTOMER,
        transport=transport, locks=TurnLocks(), now=_NOW,
    )


def _cycle_session(storage, session_id: str) -> None:
    """A cycle's own model call in `session_id`, ledgered as a cycle writes it: the bundle's kept session."""
    storage.write_model_call(AuditEntry(
        proposal_id=f"call-{session_id}", timestamp=_NOW, checkpoint_stage=CheckpointStage.inferred,
        cycle_id="cycle-1", outcome=LedgerOutcome.success, gen_ai_conversation_id=session_id,
    ))


def _call_for(transport: _Sessions, text: str) -> tuple[SessionRef | None, str | None]:
    """The session a turn's call was given, and the one it answered in, for the call on `text`."""
    matches = [(given, answered) for newest, given, answered in transport.calls if newest == text]
    assert matches, f"no call for {text!r}"
    return matches[-1]


async def test_conversations_own_session(tmp_path):
    bundle = _keep_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Sessions()

    await _turn(bundle, storage, registry, executor, transport, "conv-alpha", "a1")
    await _turn(bundle, storage, registry, executor, transport, "conv-beta", "b1")
    _, alpha_first = _call_for(transport, "a1")
    _, beta_first = _call_for(transport, "b1")
    assert alpha_first is not None and beta_first is not None and alpha_first != beta_first

    _cycle_session(storage, "cycle-sess")
    cycle_kept = storage.kept_session()
    assert cycle_kept is not None and cycle_kept.id == "cycle-sess"

    await _turn(bundle, storage, registry, executor, transport, "conv-alpha", "a2")
    await _turn(bundle, storage, registry, executor, transport, "conv-beta", "b2")

    alpha_again, _ = _call_for(transport, "a2")
    beta_again, _ = _call_for(transport, "b2")
    assert alpha_again is not None and alpha_again.id == alpha_first
    assert beta_again is not None and beta_again.id == beta_first
    assert storage.kept_session() == cycle_kept
    assert "cycle-sess" not in {given.id for _, given, _ in transport.calls if given is not None}


async def test_resumed_turn_sends_new_message(tmp_path):
    bundle = _keep_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Sessions()

    await _turn(bundle, storage, registry, executor, transport, "conv-c", "c1")
    before = len(transport.messages)
    await _turn(bundle, storage, registry, executor, transport, "conv-c", "c2")

    sent = transport.messages[before:]
    assert len(sent) == 1
    # The format instruction, then the one new customer message: the session holds the rest.
    assert [m.content for m in sent[0][1:]] == ["c2"]


async def test_resumed_turn_sends_unseen_events(tmp_path):
    bundle = _keep_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Sessions()

    await _turn(bundle, storage, registry, executor, transport, "conv-e", "e1")
    storage.append_turn(
        "conv-e", turn_id="event-1", role="event", text="held action released", ts=_LATER,
    )
    before = len(transport.messages)
    await _turn(bundle, storage, registry, executor, transport, "conv-e", "e2")

    sent = transport.messages[before:]
    assert [m.content for m in sent[0][1:]] == [
        "(Not a customer message. A release event on this conversation: held action released)", "e2",
    ]
    assert sent[0][1].role.value == "user"


async def test_session_replaced_on_revision_change(tmp_path):
    bundle = _keep_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Sessions()

    await _turn(bundle, storage, registry, executor, transport, "conv-v", "v1")
    _, first = _call_for(transport, "v1")
    changed = make_bundle(
        "chat-session-test", objectives={"noop": "1 == 1"},
        behavior=BehaviorSpec(directive="another terse test agent"), inference=bundle.inference,
    )
    assert changed.revision != bundle.revision

    await _turn(changed, storage, registry, executor, transport, "conv-v", "v2")

    given, answered = _call_for(transport, "v2")
    assert given is None or given.id is None  # the session begun under the old revision is outlived: none resumed
    assert answered is not None and answered != first
    assert "v1" in [m.content for m in transport.messages[-1]]
    assert storage.conversation_session("conv-v").id == answered


async def test_lost_session_begins_whole_history(tmp_path):
    bundle = _keep_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Sessions()

    await _turn(bundle, storage, registry, executor, transport, "conv-d", "d1")
    _, first_session = _call_for(transport, "d1")
    transport.lost.add(first_session)

    result = await _turn(bundle, storage, registry, executor, transport, "conv-d", "d2")

    assert result.reply == "answer to d2"
    resumed, _ = _call_for_attempt(transport, "d2", 0)
    retried, retried_answer = _call_for_attempt(transport, "d2", 1)
    assert resumed is not None and resumed.id == first_session
    assert retried is not None and retried.id is None
    assert retried_answer is not None and retried_answer != first_session
    whole = [m.content for m in transport.messages[-1]]
    assert "d1" in whole and f"answer to d1" in whole
    assert storage.conversation_session("conv-d").id == retried_answer


def _call_for_attempt(transport: _Sessions, text: str, attempt: int) -> tuple[SessionRef | None, str | None]:
    matches = [(given, answered) for newest, given, answered in transport.calls if newest == text]
    return matches[attempt]


def test_v14_store_migrates_once(tmp_path):
    db_path = tmp_path / "v14.sqlite3"
    SqliteStorageBackend(make_bundle("v14-store", storage={"options": {"path": str(db_path)}})).close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE conversation_session")
    conn.execute("PRAGMA user_version = 14")
    conn.commit()
    conn.close()

    storage = SqliteStorageBackend(make_bundle("v14-store", storage={"options": {"path": str(db_path)}}))
    assert storage.conversation_session("conv-none") is None
    storage.close()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION == 17
    conn.close()

    again = SqliteStorageBackend(make_bundle("v14-store", storage={"options": {"path": str(db_path)}}))
    again.close()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 17
    conn.close()
