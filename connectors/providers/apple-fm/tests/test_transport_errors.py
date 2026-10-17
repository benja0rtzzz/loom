"""Status-code -> named-`TransportError` mapping (`transport.py`). Mostly
pure logic, no library and no model -- the status codes themselves come
from `FoundationModelsCBindings.swift`'s own `StatusCode` enum (mirrored,
not guessed, in `_bindings.py`'s docstring), not from calling anything.

The exception is `test_probe_raises_model_unavailable`
below, which drives `probe()`/`_probe_sync` through a stand-in library --
only `ModelUnavailableError`'s
construction was tested, never the branch in `_probe_sync` that raises it.
The stand-in replaces `FMSystemLanguageModelIsAvailable`/
`FMSystemLanguageModelCreate` only; it never touches the real framework or
produces a model answer.
"""

from __future__ import annotations

import asyncio
import ctypes

import pytest
from loom.inference.types import TransportError
from minimal_bundle import minimal_bundle

from loom_apple_fm._bindings import FoundationModelsLibrary, StatusCode, UnavailableReason
from loom_apple_fm.transport import (
    AppleFoundationModelsTransport,
    ContextWindowExceededError,
    GuardrailViolationError,
    ModelUnavailableError,
    RefusalError,
    _raise_for_status,
    _unwrap_text,
)


def test_success_status_does_not_raise():
    _raise_for_status(StatusCode.SUCCESS)


@pytest.mark.parametrize(
    "status,expected",
    [
        (StatusCode.EXCEEDED_CONTEXT_WINDOW_SIZE, ContextWindowExceededError),
        (StatusCode.GUARDRAIL_VIOLATION, GuardrailViolationError),
        (StatusCode.REFUSAL, RefusalError),
    ],
)
def test_named_statuses_raise_own_class(status, expected):
    with pytest.raises(expected) as excinfo:
        _raise_for_status(status)
    assert status.name.lower() in str(excinfo.value)


def test_unnamed_status_raises_plain_error():
    with pytest.raises(TransportError) as excinfo:
        _raise_for_status(StatusCode.RATE_LIMITED)
    assert not isinstance(excinfo.value, (ContextWindowExceededError, GuardrailViolationError, RefusalError))
    assert "rate_limited" in str(excinfo.value)


def test_unrecognized_status_raises_loudly():
    with pytest.raises(TransportError) as excinfo:
        _raise_for_status(9999)
    assert "9999" in str(excinfo.value)


def test_detail_is_appended_when_given():
    with pytest.raises(RefusalError) as excinfo:
        _raise_for_status(StatusCode.REFUSAL, "the model declined")
    assert "the model declined" in str(excinfo.value)


@pytest.mark.parametrize(
    "reason",
    [
        UnavailableReason.APPLE_INTELLIGENCE_NOT_ENABLED,
        UnavailableReason.DEVICE_NOT_ELIGIBLE,
        UnavailableReason.MODEL_NOT_READY,
    ],
)
def test_model_unavailable_names_reason(reason):
    error = ModelUnavailableError(reason)
    assert error.reason is reason
    assert reason.name.lower() in str(error)


def test_unwrap_text_unquotes_a_json_string():
    assert _unwrap_text('"the model declined"') == "the model declined"


def test_unwrap_text_keeps_non_string_json():
    assert _unwrap_text('{"not": "a string"}') == '{"not": "a string"}'


def test_unwrap_text_keeps_non_json():
    assert _unwrap_text("not json at all") == "not json at all"


class _UnavailableLibrary:
    """Stand-in for `probe()`'s native dependencies -- never the real
    framework, never a model answer. `FMSystemLanguageModelCreate` returns
    a sentinel ref (`_ensure_model` needs something to hand `probe()`);
    `FMSystemLanguageModelIsAvailable` always reports unavailable, writing
    the given `reason` through the out-param the same way the real symbol
    would.
    """

    def __init__(self, reason: UnavailableReason) -> None:
        class _Raw:
            @staticmethod
            def FMSystemLanguageModelCreate(use_case, guardrails) -> int:
                return 777

            @staticmethod
            def FMSystemLanguageModelIsAvailable(model, reason_ptr) -> bool:
                ctypes.cast(reason_ptr, ctypes.POINTER(ctypes.c_int))[0] = int(reason)
                return False

        self.raw = _Raw()


@pytest.mark.parametrize(
    "reason",
    [
        UnavailableReason.APPLE_INTELLIGENCE_NOT_ENABLED,
        UnavailableReason.DEVICE_NOT_ELIGIBLE,
        UnavailableReason.MODEL_NOT_READY,
    ],
)
def test_probe_raises_model_unavailable(reason, monkeypatch):
    monkeypatch.setattr(
        FoundationModelsLibrary, "load", classmethod(lambda cls: _UnavailableLibrary(reason))
    )
    transport = AppleFoundationModelsTransport(bundle=minimal_bundle())

    with pytest.raises(ModelUnavailableError) as excinfo:
        asyncio.run(transport.probe())

    assert excinfo.value.reason is reason
    assert reason.name.lower() in str(excinfo.value)
