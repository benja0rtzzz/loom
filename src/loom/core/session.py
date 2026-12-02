"""What a kept session is sent after its first cycle, and when it is not resumed (`inference.session: keep`).

The agent's own store holds the context it was given, so a resumed cycle carries the current
objectives and measures (`core.loop._build_messages`) and, in place of the memory block, only the
observations that arrived since the session last replied. Those are the memory policy's own
window (`memory.policies.context`, same lines, same budget) narrowed to records whose content
changed after that cycle: its clock, and not by the cycle that changed them, whose prompt already
held them. A record a polled source re-reads unchanged is not news (`StorageBackend.query_changes`).
"""

from __future__ import annotations

from ..contracts.bundle import Bundle, TieredMemory
from ..memory.policies.context import _observation_line, _within_budget
from ..storage.backend import KeptSession, StorageBackend

#: Calls in a row that got no good reply, at the end of a session, after which it is replaced: the
#: agent's store may hold a session that can no longer answer, and resuming it forever would never say.
FAILURES_BEFORE_REPLACING = 2


def arrivals(bundle: Bundle, storage: StorageBackend, kept: KeptSession) -> list[str]:
    """The memory lines of what arrived since `kept` last replied, newest first, within the policy's
    window and token budget; none when nothing did. Needs a `kept` that has replied."""
    assert kept.replied_at is not None, "a session that never replied has seen nothing to diff against"
    policy = bundle.memory  # (the other policies are refused at load)
    window = policy.hot if isinstance(policy, TieredMemory) else policy.window
    if window <= 0:
        return []
    new = [
        r for r in storage.query_changes(limit=window)
        if r["changed_at"] > kept.replied_at and (kept.replied_cycle is None or r["changed_cycle"] != kept.replied_cycle)
    ]
    return _within_budget([_observation_line(r) for r in new], policy.token_budget)


def outlived(bundle: Bundle, storage: StorageBackend, kept: KeptSession) -> bool:
    """Whether `kept` is not resumed: its last calls failed `FAILURES_BEFORE_REPLACING` times in a
    row, or its newest call was made under another bundle revision (or one no cycle record vouches
    for): the agent never sees a directive that changed since, a codex thread sends only the turns
    it has not seen. A conversation's session (`core.chat`) carries the revision it began under
    (`KeptSession.revision`), which is compared directly: its turns write no cycle record. The
    caller begins a new session and notes the one it replaced."""
    if kept.failures >= FAILURES_BEFORE_REPLACING:
        return True
    if kept.revision is not None:
        return kept.revision != bundle.revision
    records = storage.query_cycle_records(cycle_id=kept.cycle) if kept.cycle is not None else []
    return not records or records[0].revision != bundle.revision
