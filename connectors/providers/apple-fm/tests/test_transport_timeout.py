"""The provider's waits on the model are bounded:
past `timeout` a respond (plain or structured) cancels its task once and
raises `RequestTimeoutError`; a token count does the same and leaves
`usage` `None`; a host cancelling its `await complete()` cancels at once. A
callback that fires afterwards is dropped, and nothing the abandoned task
may still use is released before it. A stand-in library replaces every
native symbol `complete()` calls -- no model, no device -- and decides when
(or whether) each started request calls back. A removed bound fails a test
through the watchdog in `_in_thread` instead of hanging the suite.
"""

from __future__ import annotations

import asyncio
import ctypes
import inspect
import math
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import pytest
from loom.inference.structured import format_instruction
from loom.inference.types import Message, Role, TransportError
from minimal_bundle import minimal_bundle, typed_capability

from loom_apple_fm import _schema, transport as transport_module
from loom_apple_fm._bindings import FoundationModelsLibrary, StatusCode
from loom_apple_fm.transport import (
    AppleFoundationModelsTransport,
    RefusalError,
    RequestTimeoutError,
    _Call,
    _Request,
)

_SCHEMA_REF = 6000
# A bundle whose emission schema maps onto a native one, so setup keeps guided
# generation and the "schema" path below is the one it vetted.
_BUNDLE = minimal_bundle(typed_capability("write_budget_alert", "message"))
_SCHEMA_MESSAGE = Message(
    role=Role.system, content=format_instruction(_BUNDLE.output_schema, _BUNDLE.capabilities)
)
_USER_MESSAGE = Message(role=Role.user, content="hello")
_PATHS = {
    "plain": [_USER_MESSAGE],
    "schema": [_SCHEMA_MESSAGE, _USER_MESSAGE],
}


@dataclass
class _Started:
    """One native request the stand-in was handed: the callback and handle
    the provider gave it, to be fired (or never fired) by a test."""

    kind: str  # "plain" | "schema" | "count"
    task: int
    callback: Any
    user_info: int


@dataclass
class _StandInLibrary:
    """Counting stand-in. `mode` decides what a started respond does:
    "silent" never calls back on its own, "answer" calls back inline with
    `status`/`answer`. The first `answer_counts` token counts answer inline
    (5 tokens), the rest stay silent. `cancel_fires` mimics the real Swift
    side, whose cancelled task calls back with `UNKNOWN_ERROR`. Everything the
    provider hands the native layer to cancel/release/free is recorded."""

    mode: str = "silent"
    answer: str = "an answer"
    status: int = StatusCode.SUCCESS
    answer_counts: int = 99
    cancel_fires: bool = False
    started: list[_Started] = field(default_factory=list)  # responds
    counts: list[_Started] = field(default_factory=list)
    requests: list[_Request] = field(default_factory=list)  # the provider's own, as registered
    created: dict[str, list[int]] = field(default_factory=lambda: {"session": [], "prompt": []})
    prompt_texts: list[str] = field(default_factory=list)  # every text added to any prompt
    cancelled: list[int] = field(default_factory=list)
    released: list[int] = field(default_factory=list)
    freed: list[int] = field(default_factory=list)
    _buffers: dict[int, Any] = field(default_factory=dict)
    _contents: dict[int, str] = field(default_factory=dict)
    _next_ref: int = 4000

    def __post_init__(self) -> None:
        self.raw = self

    def _new_ref(self) -> int:
        self._next_ref += 1
        return self._next_ref

    def native_refs(self, *, schema: bool) -> set[int]:
        """Every ref the call created that a running task may still use."""
        refs = set(self.created["session"]) | set(self.created["prompt"])
        return refs | {_SCHEMA_REF} if schema else refs

    # -- setup / availability / prompt plumbing ------------------------------
    def FMSystemLanguageModelCreate(self, use_case, guardrails) -> int:
        return 1000

    def FMSystemLanguageModelIsAvailable(self, model, reason_ptr) -> bool:
        return True

    def FMComposedPromptInitialize(self) -> int:
        ref = self._new_ref()
        self.created["prompt"].append(ref)
        return ref

    def FMComposedPromptAddText(self, prompt, text) -> None:
        self.prompt_texts.append(text.decode())

    def FMLanguageModelSessionCreateFromSystemLanguageModel(self, model, instr, tools, n) -> int:
        ref = self._new_ref()
        self.created["session"].append(ref)
        return ref

    # -- the calls that wait on the model --------------------------------------
    def _begin(self, kind: str, user_info, callback) -> _Started:
        started = _Started(kind, self._new_ref(), callback, user_info)
        self.started.append(started)
        if self.mode == "answer":
            self.fire(started, self.status, self.answer)
        return started

    def FMLanguageModelSessionRespond(self, session, prompt, options, user_info, callback) -> int:
        return self._begin("plain", user_info, callback).task

    def FMLanguageModelSessionRespondWithSchema(
        self, session, prompt, schema, options, user_info, callback
    ) -> int:
        return self._begin("schema", user_info, callback).task

    def FMSystemLanguageModelTokenCountForPrompt(self, model, prompt, user_info, callback) -> int:
        started = _Started("count", self._new_ref(), callback, user_info)
        self.counts.append(started)
        if self.answer_counts > 0:
            self.answer_counts -= 1
            self.fire(started, StatusCode.SUCCESS, 5)
        return started.task

    def fire(self, started: _Started, status: int, payload: Any) -> int | None:
        """Call back as the native layer would; returns the content ref a
        structured callback was handed (which it must release)."""
        if started.kind == "plain":
            data = payload.encode()
            started.callback(status, data, len(data), started.user_info)
        elif started.kind == "count":
            started.callback(status, payload, None, started.user_info)
        else:
            ref = self._new_ref()
            self._contents[ref] = payload
            started.callback(status, ref, started.user_info)
            return ref
        return None

    def FMGeneratedContentGetJSONString(self, content_ref) -> int:
        buf = ctypes.create_string_buffer(self._contents[content_ref].encode())
        self._buffers[ctypes.addressof(buf)] = buf
        return ctypes.addressof(buf)

    def FMFreeString(self, address) -> None:
        self.freed.append(address)
        self._buffers.pop(address, None)

    # -- what the bound is for ------------------------------------------------
    def FMTaskCancel(self, task) -> None:
        self.cancelled.append(task)
        if self.cancel_fires:
            started = next(s for s in [*self.started, *self.counts] if s.task == task)
            self.fire(started, StatusCode.UNKNOWN_ERROR, 0 if started.kind == "count" else "Operation cancelled")

    def FMRelease(self, ref) -> None:
        self.released.append(ref)

    def release_everything_pending(self) -> None:
        """Unblock any waiter a test left hanging (a removed bound), so a
        failing run ends instead of hanging interpreter exit."""
        for started in [*self.started, *self.counts]:
            self.fire(started, StatusCode.SUCCESS, {"count": 0, "plain": "x", "schema": "{}"}[started.kind])


@pytest.fixture()
def lib(monkeypatch: pytest.MonkeyPatch) -> _StandInLibrary:
    stand_in = _StandInLibrary()
    monkeypatch.setattr(FoundationModelsLibrary, "load", classmethod(lambda cls: stand_in))
    monkeypatch.setattr(_schema, "build_generation_schema", lambda lib, schema, name: _SCHEMA_REF)
    monkeypatch.setattr(_schema, "generation_schema_json", lambda lib, ref: "{}")

    register = transport_module._register

    def recording_register(call):
        request, handle = register(call)
        stand_in.requests.append(request)
        return request, handle

    monkeypatch.setattr(transport_module, "_register", recording_register)
    return stand_in


def _transport(lib: _StandInLibrary, **options: Any) -> AppleFoundationModelsTransport:
    """Set up for `_BUNDLE`; the refs setup's own dry run let go are not what these tests count."""
    transport = AppleFoundationModelsTransport(bundle=_BUNDLE, **options)
    lib.released.clear()
    return transport


@pytest.fixture()
def unraisables(monkeypatch: pytest.MonkeyPatch) -> list[BaseException]:
    """An exception inside a ctypes callback is swallowed (printed, never
    raised): collect them so "no crash" is something a test can assert."""
    seen: list[BaseException] = []
    monkeypatch.setattr(sys, "unraisablehook", lambda args: seen.append(args.exc_value))
    return seen


@pytest.fixture(autouse=True)
def _no_registered_requests_leak_between_tests():
    transport_module._REQUESTS.clear()
    yield
    transport_module._REQUESTS.clear()


def _in_thread(lib, fn, *, watchdog: float = 5.0) -> tuple[Any, float]:
    """`fn()` on its own thread. Returns `(result_or_exception, seconds)`.
    Fails the test, never hangs it, when `fn` has not returned after
    `watchdog` seconds."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as error:  # noqa: BLE001 -- handed to the test
            box["value"] = error

    start = time.monotonic()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(watchdog)
    if thread.is_alive():
        # Keep unblocking whatever the stuck call starts next, so a failing
        # run ends instead of leaving a worker that hangs interpreter exit.
        deadline = time.monotonic() + 5
        while thread.is_alive() and time.monotonic() < deadline:
            lib.release_everything_pending()
            thread.join(0.05)
        pytest.fail(f"the call had not returned after {watchdog}s: a wait is unbounded")
    return box["value"], time.monotonic() - start


def _complete(transport, lib, messages, *, watchdog: float = 5.0) -> tuple[Any, float]:
    """`transport.complete(messages)` on its own loop."""
    return _in_thread(lib, lambda: asyncio.run(transport.complete(messages)), watchdog=watchdog)


# -- the bound on a respond -----------------------------------------------------


@pytest.mark.parametrize("path", _PATHS)
def test_silent_callback_times_out_cancels(lib, path):
    """Fails if: the wait loses its bound (watchdog trips), `FMTaskCancel` is
    removed (`cancelled == []`) or called twice, the task ref is not
    released exactly once, the message stops naming `timeout`/the limit,
    the option stops reaching the wait (0.2 s here, not the 120 s default),
    or the callback handed native code is a per-call one instead of the
    process-lifetime one (`_bindings.py`'s comment on who keeps callbacks)."""
    transport = _transport(lib, timeout=0.2)

    error, seconds = _complete(transport, lib, _PATHS[path])

    assert isinstance(error, RequestTimeoutError)
    assert isinstance(error, TransportError)
    assert "timeout" in str(error) and "0.2" in str(error)
    assert error.timeout == 0.2
    assert 0.15 <= seconds < 3
    [started] = lib.started
    assert lib.cancelled == [started.task]
    assert lib.released.count(started.task) == 1
    assert started.callback is (
        transport_module._on_response if path == "plain" else transport_module._on_structured_response
    )


@pytest.mark.parametrize("path", _PATHS)
def test_answer_in_time_returns_no_cancel(lib, path):
    """Fails if: the task is cancelled on the happy path, a task ref is not
    released once, the usage counts stop flowing through the count callback,
    the call's own refs are not released at the end, or a request handle is
    left registered."""
    lib.mode = "answer"
    lib.answer = "hello back" if path == "plain" else '{"ok": true}'
    transport = _transport(lib, timeout=5)

    completion, _ = _complete(transport, lib, _PATHS[path])

    assert completion.text == lib.answer
    assert completion.usage.total_tokens == 10
    assert lib.cancelled == []
    [started] = lib.started
    assert lib.released.count(started.task) == 1
    for ref in lib.native_refs(schema=path == "schema"):
        assert lib.released.count(ref) == 1
    assert transport_module._REQUESTS == {}


@pytest.mark.parametrize("path", _PATHS)
def test_failure_status_raises_named_error(lib, path):
    """Fails if: a callback stops carrying the status/text into `_raise_for_status`."""
    lib.mode, lib.status = "answer", StatusCode.REFUSAL
    lib.answer = "the model declined" if path == "plain" else '"the model declined"'

    error, _ = _complete(_transport(lib, timeout=5), lib, _PATHS[path])

    assert isinstance(error, RefusalError)
    assert "the model declined" in str(error)


# -- the late callback ------------------------------------------------------------


@pytest.mark.parametrize("path", _PATHS)
def test_late_answer_dropped_next_call_works(lib, unraisables, path):
    """Fails if: a late callback writes into the finished request (`deliver`
    ignoring `abandoned`), leaves its handle registered, crashes, or
    (schema) fails to free the JSON string / release the content it was
    handed exactly once; or the same instance that timed out is left unable
    to answer the next call."""
    transport = _transport(lib, timeout=0.2)
    error, _ = _complete(transport, lib, _PATHS[path])
    assert isinstance(error, RequestTimeoutError)
    [late_started] = lib.started
    [abandoned] = transport_module._REQUESTS.values()
    assert abandoned.abandoned

    content_ref = lib.fire(late_started, StatusCode.SUCCESS, '{"late": true}')

    assert unraisables == []
    assert abandoned.outcome is None
    assert transport_module._REQUESTS == {}
    if path == "schema":
        assert lib.released.count(content_ref) == 1
        assert len(lib.freed) == 1

    lib.mode, lib.answer = "answer", '{"fresh": true}'
    completion, _ = _complete(transport, lib, _PATHS[path])  # the same instance
    assert completion.text == '{"fresh": true}'


def test_old_late_answer_skips_current_call(lib, unraisables):
    """Fails if: any request state outlives its call -- a shared outcome/event,
    or a handle reused across calls -- so call A's late answer resolves call B."""
    _complete(_transport(lib, timeout=0.2), lib, _PATHS["plain"])  # A times out
    [old] = lib.started
    current: dict[str, Any] = {}

    def run_current() -> None:
        current["result"], _ = _complete(
            _transport(lib, timeout=10), lib, _PATHS["plain"]
        )

    thread = threading.Thread(target=run_current, daemon=True)
    thread.start()
    deadline = time.monotonic() + 3
    while len(lib.started) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(lib.started) == 2

    lib.fire(old, StatusCode.SUCCESS, "stale answer from the old call")
    thread.join(0.3)
    assert thread.is_alive(), "the old call's late answer completed the current call"
    lib.fire(lib.started[1], StatusCode.SUCCESS, "the current answer")
    thread.join(5)

    assert current["result"].text == "the current answer"
    assert unraisables == []


def test_cancelled_callback_is_a_timeout(lib, unraisables):
    """Fails if: the request is marked abandoned only after `FMTaskCancel` (the
    cancellation callback, fired inside it as the real Swift side does, would
    write its `UNKNOWN_ERROR` into the finished request)."""
    lib.cancel_fires = True
    transport = _transport(lib, timeout=0.2)

    error, _ = _complete(transport, lib, _PATHS["plain"])

    assert isinstance(error, RequestTimeoutError)
    assert lib.cancelled == [lib.started[0].task]
    [request] = lib.requests
    assert request.abandoned and request.outcome is None
    assert unraisables == []
    assert transport_module._REQUESTS == {}


def test_result_at_deadline_is_returned():
    """Fails if: `wait` decides "timed out" from the event alone instead of
    re-checking the outcome under the lock the callback delivers under --
    the answer would be thrown away and an already-finished task cancelled."""
    request = _Request(_Call(raw=None))  # type: ignore[arg-type]

    class _DeadlineThenAnswer(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert request.deliver(StatusCode.SUCCESS, "just in time")
            return False  # the deadline fired; the answer landed right behind it

    request._done = _DeadlineThenAnswer()

    assert request.wait(0.01) == (StatusCode.SUCCESS, "just in time")
    assert not request.abandoned


def test_abandoned_refs_released_once():
    """Fails if: `release_held` hands out the same refs twice (not clearing
    what it took) -- a double `FMRelease` is a native crash."""
    released: list[int] = []

    class _Raw:
        FMRelease = staticmethod(released.append)

    call = _Call(_Raw())  # type: ignore[arg-type]
    call.own(11)
    call.own(12)
    request = _Request(call)
    request.interrupt()  # never waits out a clock: this test must not hang if a bound goes
    assert request.wait(30) is None  # abandoned: the call's refs are the request's now

    request.release_held()
    request.release_held()

    assert sorted(released) == [11, 12]
    assert call.take_refs() == []


# -- nothing native is freed under a running task -------------------------------


@pytest.mark.parametrize("path", _PATHS)
def test_refs_freed_only_by_late_callback(
    lib, unraisables, path
):
    """Fails if: the call's own `finally` still releases the session, prompt
    or schema ref on a timeout (the abandoned task may be using them), the
    late callback does not release what it was handed, or a second callback
    for the same handle releases anything again."""
    transport = _transport(lib, timeout=0.2)
    error, _ = _complete(transport, lib, _PATHS[path])
    assert isinstance(error, RequestTimeoutError)
    [started] = lib.started
    held = lib.native_refs(schema=path == "schema")
    assert len(held) == (3 if path == "schema" else 2)

    assert held.isdisjoint(lib.released), "refs freed under a task that may still run"

    lib.fire(started, StatusCode.SUCCESS, '{"late": true}')
    lib.fire(started, StatusCode.SUCCESS, '{"late": true}')  # a second callback must not re-release

    for ref in held:
        assert lib.released.count(ref) == 1
    assert unraisables == []


# -- the bound on a token count --------------------------------------------------


@pytest.mark.parametrize("answered_counts", [0, 1])
def test_hung_token_count_gives_no_usage(
    lib, unraisables, answered_counts
):
    """Fails if: the count wait loses its bound (watchdog trips), `usage` stops
    absorbing the timeout (the answer already in hand would be lost to an
    exception), the count task is not cancelled once, the refs it may still
    use (the call's prompt, and the response prompt when the second count is
    the one that hangs) are released before its late callback or not
    after it, or the count callback is a per-call one."""
    lib.mode, lib.answer = "answer", "the answer"
    lib.answer_counts = answered_counts
    transport = _transport(lib, timeout=0.2)

    completion, seconds = _complete(transport, lib, _PATHS["plain"])

    assert completion.text == "the answer"
    assert completion.usage is None
    assert 0.15 <= seconds < 3
    assert len(lib.counts) == answered_counts + 1
    hung = lib.counts[-1]
    assert hung.callback is transport_module._on_count
    assert lib.cancelled == [hung.task]
    assert lib.released.count(hung.task) == 1
    held = lib.native_refs(schema=False)
    assert len(held) == 2 + answered_counts  # session, prompt, (+ response prompt)
    assert held.isdisjoint(lib.released)

    lib.fire(hung, StatusCode.SUCCESS, 7)

    for ref in held:
        assert lib.released.count(ref) == 1
    assert unraisables == []
    assert transport_module._REQUESTS == {}


# -- the host cancels its await ---------------------------------------------------


def test_host_cancel_cancels_native_task(lib, unraisables):
    """Fails if: `complete()` stops telling the worker when its `await` is
    cancelled (the default 120 s limit is the only thing left, so the
    watchdog trips), the interrupt does not abandon the request, or the
    refs are released under the task or not after its late callback."""
    transport = _transport(lib)  # the 120 s default: only the host can end this
    box: dict[str, Any] = {}

    async def scenario() -> None:
        task = asyncio.ensure_future(transport.complete(_PATHS["plain"]))
        while not lib.started:
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            box["cancelled"] = True

    _, seconds = _in_thread(lib, lambda: asyncio.run(scenario()), watchdog=5)

    assert box["cancelled"] and seconds < 3
    [started] = lib.started
    assert lib.cancelled == [started.task]
    assert lib.released.count(started.task) == 1
    [request] = lib.requests
    assert request.abandoned and request.interrupted and request.outcome is None
    held = lib.native_refs(schema=False)
    assert held.isdisjoint(lib.released)

    lib.fire(started, StatusCode.SUCCESS, "late")

    for ref in held:
        assert lib.released.count(ref) == 1
    assert unraisables == []


def test_cancel_before_start_still_stops(lib):
    """Fails if: `attach` forgets a cancel that landed before the request
    existed (the worker would wait out the whole limit)."""
    transport = _transport(lib, timeout=30)
    asyncio.run(transport.probe())
    call = _Call(lib.raw)
    call.cancel()

    error, seconds = _in_thread(
        lib, lambda: transport._complete_sync(_PATHS["plain"], call), watchdog=3
    )

    assert isinstance(error, TransportError) and not isinstance(error, RequestTimeoutError)
    assert "cancelled" in str(error)
    assert seconds < 2
    [started] = lib.started
    assert lib.cancelled == [started.task]


# -- the option -----------------------------------------------------------------


def test_the_default_limit_is_120_seconds():
    """Fails if: the default drifts from the 120 s the issue's SCOPE fixed
    (on-device answers ran 7-8 s: that is a hang, not a slow answer)."""
    default = inspect.signature(AppleFoundationModelsTransport).parameters["timeout"].default
    assert default == 120.0
    assert AppleFoundationModelsTransport(bundle=minimal_bundle())._timeout == 120.0


@pytest.mark.parametrize("bad", [0, -1, math.inf, math.nan])
def test_non_positive_or_inf_limit_refused(bad):
    """Fails if: the constructor accepts a limit that means "no bound" (or
    an instant one) -- the hang this exists to rule out, spellable again."""
    with pytest.raises(ValueError, match="timeout"):
        AppleFoundationModelsTransport(bundle=minimal_bundle(), timeout=bad)


# -- what the token counts are taken on ----------------------------------------


@pytest.mark.parametrize("path", _PATHS)
def test_tokens_are_counted_on_the_reply(lib, path):
    """Fails if: the completion-token count is taken on anything but the
    model's own reply, byte for byte (a count on a rewritten text would
    report tokens the model never produced)."""
    lib.mode = "answer"
    lib.answer = "hello back" if path == "plain" else '{"ok":   true,"n": 1}'

    completion, _ = _complete(_transport(lib, timeout=5), lib, _PATHS[path])

    assert lib.prompt_texts == ["hello", lib.answer]  # the user's message, then the reply
    assert completion.text == lib.answer
    assert completion.usage.completion_tokens == 5
