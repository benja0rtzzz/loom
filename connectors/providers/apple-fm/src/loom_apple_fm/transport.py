"""`AppleFoundationModelsTransport` -- `ChatTransport` (Loom's
`src/loom/inference/transport.py`) over Apple Foundation Models' C ABI
(`_bindings.py`), `locality: local` (ADR 0012's `HostTransport` structural
marker -- a bundle under `provider: host` passes an instance of this in).

Exercised against the real model only on a paired iPhone (maintainer
ruling 2026-10-02) -- every function here is
reachable on the Mac too (the C library builds and dlopens there,
`native/build.sh macos`), but nothing in this module's own test suite calls
one that touches `SystemLanguageModel`/`LanguageModelSession`; that's
`tests/test_transport_errors.py`'s own discipline, not a guard here.
"""

from __future__ import annotations

import asyncio
import ctypes
import itertools
import json
import logging
import math
import threading
from typing import Any, Sequence

from loom.contracts.bundle import Bundle, Locality
from loom.inference.schema import emission_json_schema
from loom.inference.transport import ChatTransport
from loom.inference.types import Completion, Message, Role, TokenUsage, TransportError

from . import _schema
from ._bindings import (
    FoundationModelsLibrary,
    Guardrails,
    ResponseCallback,
    StatusCode,
    StructuredResponseCallback,
    TokenCountCallback,
    UnavailableReason,
    UseCase,
)

#: The fixed sentence `loom.inference.structured.format_instruction` always
#: emits right before `json.dumps(emission_json_schema(...))` -- the only
#: hook this module has into "what schema is the model being asked for"
#: without `complete()` growing a schema parameter of its own (out of
#: `ChatTransport`'s contract). A message that doesn't carry it, or whose
#: schema is not the one setup dry-ran, gets plain `respond()`;
#: `_schema.py`'s module docstring says what maps.
_SCHEMA_MARKER = "It must validate against this JSON Schema"

#: The native name of the emission schema, in the dry run and in every request.
_SCHEMA_NAME = "LoomEmission"

_log = logging.getLogger(__name__)


class ModelUnavailableError(TransportError):
    """`FMSystemLanguageModelIsAvailable` returned false. `reason` names
    which of the three documented causes (Apple Intelligence off, device
    not eligible, model not ready) -- never a bare "unavailable"."""

    def __init__(self, reason: UnavailableReason) -> None:
        self.reason = reason
        super().__init__(f"Apple Foundation Models unavailable: {reason.name.lower()}")


class ContextWindowExceededError(TransportError):
    """`StatusCode.EXCEEDED_CONTEXT_WINDOW_SIZE` -- the composed prompt plus
    instructions and session history overran the model's context size."""


class GuardrailViolationError(TransportError):
    """`StatusCode.GUARDRAIL_VIOLATION` -- Apple's on-device safety guardrail
    rejected the input or the output, distinct from a model-chosen refusal."""


class RefusalError(TransportError):
    """`StatusCode.REFUSAL` -- the model declined to respond."""


class RequestTimeoutError(TransportError):
    """The native request did not call back within the transport's `timeout`.
    Its task was cancelled (`FMTaskCancel`) and abandoned; the message names
    `timeout` and the limit (on a device, a model service that never called
    back hung the host's cycle for good)."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        super().__init__(
            f"Foundation Models request failed: timeout after {timeout:g}s (task cancelled)"
        )


_NAMED_STATUS_ERRORS: dict[StatusCode, type[TransportError]] = {
    StatusCode.EXCEEDED_CONTEXT_WINDOW_SIZE: ContextWindowExceededError,
    StatusCode.GUARDRAIL_VIOLATION: GuardrailViolationError,
    StatusCode.REFUSAL: RefusalError,
}


def _raise_for_status(status: int, detail: str | None = None) -> None:
    """Never returns a half-result (`ChatTransport.complete`'s own contract):
    `status == SUCCESS` returns quietly; anything else raises, named when
    the status is one of the three the issue calls out, `TransportError`
    with the raw status otherwise -- still loud, never swallowed."""
    if status == StatusCode.SUCCESS:
        return
    try:
        code = StatusCode(status)
    except ValueError:
        raise TransportError(
            f"Foundation Models request failed: unrecognized status {status}"
            + (f" ({detail})" if detail else "")
        )
    error_cls = _NAMED_STATUS_ERRORS.get(code, TransportError)
    message = f"Foundation Models request failed: {code.name.lower()}"
    if detail:
        message += f" ({detail})"
    raise error_cls(message)


def _unwrap_text(raw_json: str) -> str:
    """`FMGeneratedContentGetJSONString`/error wrappers both come back as a
    JSON-encoded string (a plain string value serializes as a quoted JSON
    string); unwrap it when it parses that way, otherwise use it verbatim
    -- cosmetic (error-message detail only), never load-bearing."""
    try:
        value = json.loads(raw_json)
    except ValueError:
        return raw_json
    return value if isinstance(value, str) else raw_json


def _release(raw: ctypes.CDLL, refs: list[int]) -> None:
    for ref in reversed(refs):  # last acquired, first released
        raw.FMRelease(ref)


class _Call:
    """What one `complete()` owns on the native side, and how its host can
    stop it: the refs it releases when it ends, and a cancel signal that
    stops the wait in progress. Created per call and passed explicitly,
    never instance state (the routine's "no state outlives the call").
    """

    def __init__(self, raw: ctypes.CDLL) -> None:
        self.raw = raw
        self._refs: list[int] = []
        self._lock = threading.Lock()
        self._cancelled = False
        self._request: _Request | None = None

    def own(self, ref: int) -> int:
        self._refs.append(ref)
        return ref

    def take_refs(self) -> list[int]:
        """Hands the refs to whoever releases them: an abandoned request."""
        refs, self._refs = self._refs, []
        return refs

    def release_refs(self) -> None:
        _release(self.raw, self.take_refs())

    def attach(self, request: _Request) -> None:
        with self._lock:
            self._request = request
            cancelled = self._cancelled
        if cancelled:  # the host gave up before this request started
            request.interrupt()

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            request = self._request
        if request is not None:
            request.interrupt()


class _Request:
    """One in-flight native call (a respond or a token count): where its
    callback delivers and where the waiting thread collects, under one lock
    so a callback racing the deadline either lands first (the waiter returns
    it) or finds the request abandoned and is dropped -- never a write into a
    finished call. Abandoning (timeout, or the host cancelling) hands the
    call's refs to the request: the task being cancelled may still be using
    them, so its late callback releases them, never the call's own `finally`.
    """

    def __init__(self, call: _Call) -> None:
        self.raw = call.raw  # a late callback still needs it to free what it was handed
        self.outcome: tuple[int, Any] | None = None
        self.abandoned = False
        self.interrupted = False  # the host cancelled, as opposed to a timeout
        self._call = call
        self._held: list[int] = []
        self._lock = threading.Lock()
        self._done = threading.Event()
        call.attach(self)

    def deliver(self, status: int, payload: Any) -> bool:
        with self._lock:
            if self.abandoned:
                return False
            self.outcome = (status, payload)
            self._done.set()
            return True

    def interrupt(self) -> None:
        with self._lock:
            if self.outcome is None:
                self.interrupted = True
        self._done.set()

    def wait(self, timeout: float) -> tuple[int, Any] | None:
        """The delivered `(status, payload)`; `None` when `timeout` elapsed (or
        the host cancelled) first, which abandons the request and takes the
        call's refs, atomically with deciding nothing was delivered."""
        self._done.wait(timeout)
        with self._lock:
            if self.outcome is None:
                self.abandoned = True
                self._held = self._call.take_refs()
            return self.outcome

    def release_held(self) -> None:
        with self._lock:
            held, self._held = self._held, []
        _release(self.raw, held)


#: Requests by the handle passed to the C layer as `userInfo` -- a native
#: callback carries only a `void *`. An entry is per call and removed by its
#: own callback, which also runs *after* a timeout (cancellation's callback,
#: or a late answer); one whose callback never fires stays, with the refs it
#: holds: a small set per hang, never a use-after-free. The callbacks below
#: are module-level and never freed: a ctypes callback freed while native
#: code still holds it crashes the process when it fires, and an abandoned
#: request can fire at any later time.
_REQUESTS: dict[int, _Request] = {}
_REQUEST_IDS = itertools.count(1)


def _register(call: _Call) -> tuple[_Request, int]:
    """Before the native call, not after: a callback may fire before it returns."""
    request = _Request(call)
    handle = next(_REQUEST_IDS)
    _REQUESTS[handle] = request
    return request, handle


@ResponseCallback
def _on_response(status: int, content: Any, length: int, user_info: Any) -> None:
    request = _REQUESTS.pop(user_info, None)
    if request is None:  # no live handle: this one was already answered
        return
    text = ctypes.string_at(content, length).decode("utf-8", errors="replace") if content else ""
    if not request.deliver(status, text):
        request.release_held()


@StructuredResponseCallback
def _on_structured_response(status: int, content_ref: Any, user_info: Any) -> None:
    request = _REQUESTS.pop(user_info, None)
    if request is None:  # no live handle: this one was already answered
        return
    raw = request.raw
    text = ""
    if content_ref:
        raw_json = raw.FMGeneratedContentGetJSONString(content_ref)
        if raw_json:
            value = ctypes.cast(raw_json, ctypes.c_char_p).value
            raw.FMFreeString(raw_json)
            text = value.decode("utf-8") if value else ""
        raw.FMRelease(content_ref)  # ours to release, delivered or dropped
    if not request.deliver(status, text):
        request.release_held()


@TokenCountCallback
def _on_count(status: int, count: int, error_description: Any, user_info: Any) -> None:
    request = _REQUESTS.pop(user_info, None)
    if request is None:  # no live handle: this one was already answered
        return
    if not request.deliver(status, count):
        request.release_held()


class AppleFoundationModelsTransport(ChatTransport):
    """One Foundation Models session per `complete()` call -- the base
    contract hands every call the *full* message history (same statelessness
    `HttpChatTransport`/`MlxChatTransport` honor), and `LanguageModelSession`
    has no hook to resume from an OpenAI-shaped message list, only from its
    own saved transcript. Mechanism decision, not a meaning question
    (CLAUDE.md's discriminator): leading `system` messages become the
    session's `instructions`; everything else is folded, role-labelled,
    into one `FMComposedPrompt` (Foundation Models' prompt is one turn, not
    a transcript).

    Setup dry-runs the `bundle`'s emission schema through the native builder
    once: guided generation if it builds, else `prompt_fallback` for every
    request, with `fallback_reason` saying why. A native `invalid_schema` on
    the schema it vetted retries that request the same way and moves every
    later one there too: the decision only ever moves toward the fallback.
    """

    locality = Locality.local  # ADR 0012 `HostTransport` self-declaration

    def __init__(
        self,
        *,
        bundle: Bundle,
        use_case: UseCase = UseCase.GENERAL,
        guardrails: Guardrails = Guardrails.DEFAULT,
        timeout: float = 120.0,
    ) -> None:
        # `timeout` (seconds) bounds each native request: past it the task is
        # cancelled and `RequestTimeoutError` raised. On-device answers ran
        # 7-8 s, so 120 s is a hang, not a slow answer. Always finite --
        # "no bound" is the hang this exists to rule out.
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError(
                f"timeout must be a positive, finite number of seconds, got {timeout!r}"
            )
        self._use_case = use_case
        self._guardrails = guardrails
        self._timeout = float(timeout)
        self._library: FoundationModelsLibrary | None = None
        self._model: int | None = None  # FMSystemLanguageModelRef, +1 retained once
        self._setup_lock = threading.Lock()
        # Decided once, for this bundle, before any cycle: a native build failure
        # inside a cycle fails it on the phone.
        schema = emission_json_schema(bundle.output_schema, bundle.capabilities)
        self.fallback_reason: str | None = None  # why prompt_fallback, once it is
        self._vetted: dict[str, Any] | None = schema
        reason = self._dry_run(schema)
        if reason is not None:
            self._fall_back(reason)

    def _fall_back(self, reason: str) -> None:
        """The one way the decision changes, and only toward `prompt_fallback`:
        nothing sets `_vetted` again, so it never moves back. The first reason stays."""
        if self.fallback_reason is None:
            self.fallback_reason = reason
        self._vetted = None
        _log.warning("Foundation Models: prompt_fallback, %s", reason)

    def _dry_run(self, schema: dict[str, Any]) -> str | None:
        """Builds `schema` natively as a request would and reads it back through
        the native builder, which is what rejects it; the reason it cannot, else
        `None`. Never raises: any failure here picks `prompt_fallback`, which
        validates identically (DESIGN.md §5)."""
        if not _schema.maps_cleanly(schema):
            return "the schema does not map cleanly onto a native generation schema"
        try:
            library = self._lib()
            ref = _schema.build_generation_schema(library, schema, name=_SCHEMA_NAME)
            try:
                _schema.generation_schema_json(library, ref)
            finally:
                library.raw.FMRelease(ref)
        except Exception as error:  # noqa: BLE001 -- whatever it was, the fallback is safe
            return f"{type(error).__name__}: {error}"
        return None

    def _lib(self) -> FoundationModelsLibrary:
        if self._library is None:
            self._library = FoundationModelsLibrary.load()
        return self._library

    async def probe(self) -> None:
        """Re-checked on every call via `complete()` too (not just once,
        unlike `MlxChatTransport`'s one-time model load) -- availability can
        flip mid-run (Apple Intelligence toggled off, the device going
        thermally throttled into "not ready"), and a stale green check
        would be exactly the silent mid-run surprise `ChatTransport.probe`'s
        own docstring rules out."""
        await asyncio.to_thread(self._probe_sync)

    def _probe_sync(self) -> None:
        raw = self._ensure_model()
        reason = ctypes.c_int(UnavailableReason.UNKNOWN)
        if not raw.FMSystemLanguageModelIsAvailable(self._model, ctypes.byref(reason)):
            raise ModelUnavailableError(UnavailableReason(reason.value))

    def _ensure_model(self) -> ctypes.CDLL:
        """One-time native setup -- fetching `self._model` -- made
        single-flight under `_setup_lock` (the previous unguarded
        check-then-set let two concurrent `complete()` calls each run `FMSystemLanguageModelGetDefault`).
        The lock-free fast path keeps every call after the first cheap;
        only the one call that actually sets `self._model` ever takes the
        lock, and it re-checks inside the lock so a second thread that
        raced into the lock doesn't redo the native call."""
        if self._model is not None:
            return self._lib().raw
        with self._setup_lock:
            if self._model is None:
                raw = self._lib().raw
                # `FMSystemLanguageModelCreate` is `Unmanaged.passRetained`
                # (header's own memory convention, same as `GetDefault`) --
                # fetched once, ever, and released in `aclose()`; re-fetching
                # every probe would leak one retain per call for no benefit
                # (availability is still live on an already-retained ref).
                # Constructed (not `GetDefault`) so `__init__`'s `use_case`/
                # `guardrails` actually reach the model (they were accepted and
                # exported but never threaded to any native call).
                self._model = raw.FMSystemLanguageModelCreate(
                    self._use_case, self._guardrails
                )
        return self._lib().raw

    async def aclose(self) -> None:
        if self._model is not None:
            raw = self._lib().raw
            await asyncio.to_thread(raw.FMRelease, self._model)
            self._model = None

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        await self.probe()
        call = _Call(self._lib().raw)
        try:
            return await asyncio.to_thread(self._complete_sync, list(messages), call)
        except asyncio.CancelledError:
            # The worker thread can't be interrupted, only told: it cancels
            # the native task and gives up at once, instead of waiting out
            # `timeout` on a request nobody is waiting for.
            call.cancel()
            raise

    # -- synchronous body, run via asyncio.to_thread (mlx.py's own idiom for
    # a blocking native call inside an async method) -----------------------

    def _compose(self, messages: list[Message]) -> tuple[str | None, int]:
        raw = self._lib().raw
        system_parts = [m.content for m in messages if m.role == Role.system]
        other = [m for m in messages if m.role != Role.system]
        instructions = "\n\n".join(system_parts) if system_parts else None
        prompt = raw.FMComposedPromptInitialize()
        for m in other:
            label = "User" if m.role == Role.user else "Assistant"
            text = f"{label}: {m.content}" if len(other) > 1 else m.content
            raw.FMComposedPromptAddText(prompt, text.encode("utf-8"))
        return instructions, prompt

    def _schema_for(self, messages: list[Message]) -> int | None:
        for m in messages:
            if m.role != Role.system or _SCHEMA_MARKER not in m.content:
                continue
            start = m.content.find("{")
            if start < 0:
                continue
            try:
                schema = json.loads(m.content[start:])
            except ValueError:
                continue
            if schema != self._vetted:
                return None  # only what the dry run built reaches the native builder
            return _schema.build_generation_schema(self._lib(), schema, name=_SCHEMA_NAME)
        return None

    def _session(self, call: _Call, instructions: str | None) -> int:
        return call.own(
            call.raw.FMLanguageModelSessionCreateFromSystemLanguageModel(
                self._model, instructions.encode("utf-8") if instructions else None, None, 0
            )
        )

    def _complete_sync(self, messages: list[Message], call: _Call) -> Completion:
        try:
            instructions, prompt = self._compose(messages)
            call.own(prompt)
            session = self._session(call, instructions)
            schema_ref = self._schema_for(messages)
            text = None
            if schema_ref is not None:
                call.own(schema_ref)
                text = self._respond_with_schema(call, session, prompt, schema_ref)
                if text is None:  # refused: the fallback gets a session the refusal never touched
                    session = self._session(call, instructions)
            if text is None:
                text = self._respond(call, session, prompt)
            usage = self._usage(call, prompt, text)
        finally:
            call.release_refs()  # a no-op for refs an abandoned request took over
        return Completion(text=text, model="apple-fm", usage=usage, raw={})

    def _finish(self, task: int, request: _Request) -> tuple[int, Any]:
        """Waits at most `self._timeout` for the callback. On a timeout, or
        when the host cancelled its `await`, the task is cancelled once and
        the request abandoned (see `_Request`); `RequestTimeoutError` is
        raised for a timeout. The task ref is released exactly once."""
        raw = request.raw
        outcome = request.wait(self._timeout)
        if outcome is None:
            raw.FMTaskCancel(task)
            raw.FMRelease(task)
            if request.interrupted:
                raise TransportError("Foundation Models request cancelled: the host stopped waiting")
            raise RequestTimeoutError(self._timeout)
        raw.FMRelease(task)
        return outcome

    def _respond(self, call: _Call, session: int, prompt: int) -> str:
        raw = call.raw
        request, handle = _register(call)
        task = raw.FMLanguageModelSessionRespond(session, prompt, None, handle, _on_response)
        status, text = self._finish(task, request)
        if status != StatusCode.SUCCESS:
            _raise_for_status(status, text or None)
        return text

    def _respond_with_schema(
        self, call: _Call, session: int, prompt: int, schema_ref: int
    ) -> str | None:
        """The guided answer; `None` when the native layer refused the schema
        the dry run vetted, after moving to `prompt_fallback` for good (a schema
        only the device can reject must not fail the cycle)."""
        raw = call.raw
        request, handle = _register(call)
        task = raw.FMLanguageModelSessionRespondWithSchema(
            session, prompt, schema_ref, None, handle, _on_structured_response
        )
        status, text = self._finish(task, request)
        if status == StatusCode.INVALID_SCHEMA:
            detail = _unwrap_text(text) or StatusCode.INVALID_SCHEMA.name.lower()
            self._fall_back(f"the native respond refused the vetted schema ({detail})")
            return None
        if status != StatusCode.SUCCESS:
            _raise_for_status(status, _unwrap_text(text) or None)
        return text

    def _usage(self, call: _Call, prompt: int, response_text: str) -> TokenUsage | None:
        """Best-effort (`Completion.usage` is optional everywhere): counts
        the composed *input* prompt and a throwaway prompt built from the
        *output* text, via the same `TokenCountForPrompt` call. Known gap,
        documented rather than silently wrong: this excludes `instructions`
        (no separate call here for `FMSystemLanguageModelTokenCountForInstructions`,
        kept out of `_bindings.py`'s bound subset) -- `prompt_tokens`
        undercounts by that amount when a bundle sets a system message.
        A count that outlasts `timeout` is cancelled and the whole usage
        is `None`: the answer is already in hand."""
        raw = call.raw
        try:
            prompt_tokens = self._count_tokens(call, prompt)
            response_prompt = call.own(raw.FMComposedPromptInitialize())
            raw.FMComposedPromptAddText(response_prompt, response_text.encode("utf-8"))
            completion_tokens = self._count_tokens(call, response_prompt)
        except RequestTimeoutError:
            return None
        if prompt_tokens is None and completion_tokens is None:
            return None
        total = (
            prompt_tokens + completion_tokens
            if prompt_tokens is not None and completion_tokens is not None
            else None
        )
        return TokenUsage(
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, total_tokens=total
        )

    def _count_tokens(self, call: _Call, prompt: int) -> int | None:
        raw = call.raw
        request, handle = _register(call)
        task = raw.FMSystemLanguageModelTokenCountForPrompt(
            self._model, prompt, handle, _on_count
        )
        status, count = self._finish(task, request)
        return count if status == StatusCode.SUCCESS else None
