"""The CEL compile path under concurrent API threads.

`celpy.celparser.CELParser.CEL_PARSER` (the Lark grammar) is a class-level
singleton every `celpy.Environment` shares, so two concurrent `.compile()`
calls race on it — even across *distinct* `Environment` instances in distinct
modules (`storage/{rollup,margin}.py`, `safety/{evaluator,gate,notify,pushdown}.py`,
and their calls into `contracts/cel.py::measure_refs`, which also compiles).
`util/cel_lock.py`'s `CEL_COMPILE_LOCK` serializes every one of those
`.compile()` calls process-wide.

Structural + mechanistic, both against the *real* call sites: every module
shares the one lock object, and no two threads are ever inside
`celpy.Environment.compile` concurrently when hammered through all six call
sites at once (verified failing, peak>1, with the lock pulled from one site —
journal has the dropped malformed-expression variant and why).
"""

from __future__ import annotations

import concurrent.futures
import threading
import time

import celpy

from loom.contracts.action import ActionProposal, ApprovalMode, Principal, PrincipalKind, RiskTier
from loom.contracts.bundle import Capability, NotificationRule
from loom.safety import evaluator as evaluator_mod
from loom.safety import gate as gate_mod
from loom.safety import notify as notify_mod
from loom.safety import pushdown as pushdown_mod
from loom.safety.evaluator import evaluate_condition
from loom.safety.gate import evaluate_gate
from loom.safety.notify import evaluate_notifications
from loom.storage import margin as margin_mod
from loom.storage import rollup as rollup_mod
from loom.storage.margin import compute_margin
from loom.storage.rollup import compile_row_predicate
from loom.util.cel_lock import CEL_COMPILE_LOCK


# --- structural: every locked call site shares the ONE lock object -----------------


def test_compile_sites_share_one_lock():
    # A per-module lock would not do -- the race is on a class-level object
    # shared across ALL `Environment`s, so anything less than object identity
    # with the single `CEL_COMPILE_LOCK` leaves a gap between modules.
    assert rollup_mod.CEL_COMPILE_LOCK is CEL_COMPILE_LOCK
    assert pushdown_mod.CEL_COMPILE_LOCK is CEL_COMPILE_LOCK
    assert evaluator_mod.CEL_COMPILE_LOCK is CEL_COMPILE_LOCK
    assert gate_mod.CEL_COMPILE_LOCK is CEL_COMPILE_LOCK
    assert notify_mod.CEL_COMPILE_LOCK is CEL_COMPILE_LOCK
    # `storage/margin.py::compute_margin` compiled the
    # condition it's given outside this lock, undisclosed -- a sixth call
    # site that raced every other module's `.compile()` on the same
    # class-level parser (ADR 0003).
    assert margin_mod.CEL_COMPILE_LOCK is CEL_COMPILE_LOCK


# --- mechanistic: no two threads are ever inside celpy's compile concurrently ------


def test_concurrent_compiles_never_overlap(monkeypatch):
    """Instruments the real `celpy.Environment.compile` -- the method every
    locked call site ultimately reaches, directly or via `measure_refs` --
    to record peak concurrent occupancy. Exercises all six call sites (plus
    `measure_refs`'s own compile, via `evaluate_gate`/`evaluate_condition`/
    `evaluate_notifications`) from a thread pool with an artificial sleep
    inside the instrumented method to widen the race window past what timing
    luck could hide. Without `CEL_COMPILE_LOCK` around even ONE of these call
    sites, this fails close to deterministically (peak > 1) at this worker
    count; with the lock in place on all of them, peak is 1 by construction --
    a `threading.Lock` cannot be held by two threads at once."""
    real_compile = celpy.Environment.compile
    state_lock = threading.Lock()
    in_flight = 0
    peak = 0

    def instrumented(self, text):
        nonlocal in_flight, peak
        with state_lock:
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            time.sleep(0.005)
            return real_compile(self, text)
        finally:
            with state_lock:
                in_flight -= 1

    monkeypatch.setattr(celpy.Environment, "compile", instrumented)

    cap = Capability(method="do_thing", risk=RiskTier.mutating, approval=ApprovalMode.auto, condition="m.spend < 100")
    actor = Principal(id="u1", kind=PrincipalKind.human)
    rules = {"r": NotificationRule(when="m.spend < 100 && out.recommendation == 'buy'")}

    calls = [
        lambda i: compile_row_predicate(f"id == '{i}'"),
        lambda i: pushdown_mod.narrow(f"id == '{i}'"),
        lambda i: evaluate_gate(cap, actor, {"spend": i}, ActionProposal(method="do_thing", rationale="r")),
        lambda i: evaluate_condition("m.spend < 100", {"spend": i}),
        lambda i: evaluate_notifications(rules, {"recommendation": "buy"}, {"spend": i}),
        lambda i: compute_margin(f"m.spend < {i}", {"spend": i - 1}),
    ]

    def worker(i: int) -> None:
        calls[i % len(calls)](i)

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(worker, range(80)))

    assert in_flight == 0  # every entry was balanced by its exit
    assert peak == 1, f"observed {peak} concurrent celpy.Environment.compile() calls -- the lock did not serialize them"
