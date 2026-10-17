"""A transport set up for a bundle dry-runs that bundle's emission schema once,
at construction: guided generation if the native builder takes it, else
`prompt_fallback` for every request, with the reason kept and logged, never
raised into a cycle. The stand-in sits at the ctypes seam and answers no model:
it counts schema building and read-backs, and its `rejects` is what the native
builder says (`FMGenerationSchemaGetJSONString` returns NULL) about a schema
`maps_cleanly` accepted. No real mis-mapped schema is known, so rejection is
always this stand-in; the `built_library` tests use the real macOS build and
skip, naming `native/build.sh macos`, where there is none.
"""

from __future__ import annotations

import asyncio
import ctypes
import itertools
import logging
from typing import Any

import pytest
from loom.contracts import Bundle
from loom.inference.schema import emission_json_schema
from loom.inference.structured import format_instruction
from loom.inference.types import Message, Role
from minimal_bundle import minimal_bundle, typed_capability

from loom_apple_fm import _schema
from loom_apple_fm._bindings import FoundationModelsLibrary, StatusCode
from loom_apple_fm._schema import maps_cleanly
from loom_apple_fm.transport import AppleFoundationModelsTransport

_REJECTS = "contains undefined references"


class _Native:
    """Every native symbol construction and `complete()` call. A respond calls
    back inline: plain with a fixed reply, with a schema as the phone did for
    one it could not build when `rejects` is set (`INVALID_SCHEMA`), or when
    `respond_invalid` is (a schema the read-back took, which only the device
    refuses). `build_error` is what building a schema raises."""

    def __init__(
        self,
        rejects: str | None = None,
        *,
        respond_invalid: bool = False,
        build_error: Exception | None = None,
    ) -> None:
        self.raw = self
        self.rejects = rejects
        self.respond_invalid = respond_invalid
        self.build_error = build_error
        self.built: list[str] = []  # the name of every native schema created
        self.schemas: list[int] = []  # and its ref, the root first
        self.sessions: list[int] = []
        self.readbacks = 0
        self.responds: list[str] = []  # "plain" | "schema", in order
        self.released: list[int] = []
        self._ids = itertools.count(100)
        self._strings: dict[Any, Any] = {}

    def _ref(self) -> int:
        return next(self._ids)

    def _string(self, data: bytes) -> int:
        buffer = ctypes.create_string_buffer(data)
        self._strings[ctypes.addressof(buffer)] = buffer
        return ctypes.addressof(buffer)

    # -- building and reading back a schema
    def FMGenerationSchemaCreate(self, name, description) -> int:
        self.built.append(name.decode())
        self.schemas.append(self._ref())
        return self.schemas[-1]

    def FMGenerationSchemaPropertyCreate(self, name, description, type_name, optional) -> int:
        if self.build_error is not None:
            raise self.build_error
        return self._ref()

    def FMGenerationSchemaPropertyAddAnyOfGuide(self, prop, choices, count, wrapped) -> None:
        return None

    def FMGenerationSchemaAddProperty(self, schema, prop) -> None:
        return None

    def FMGenerationSchemaAddReferenceSchema(self, root, child) -> None:
        return None

    def FMGenerationSchemaGetJSONString(self, schema, code, description) -> int | None:
        self.readbacks += 1
        if self.rejects is None:
            return self._string(b"{}")
        code._obj.value = StatusCode.INVALID_SCHEMA
        description._obj.value = self.rejects.encode()
        return None

    def FMFreeString(self, address) -> None:
        self._strings.pop(address, None)

    def FMRelease(self, ref) -> None:
        self.released.append(ref)

    # -- what a request calls
    def FMSystemLanguageModelCreate(self, use_case, guardrails) -> int:
        return 1000

    def FMSystemLanguageModelIsAvailable(self, model, reason) -> bool:
        return True

    def FMComposedPromptInitialize(self) -> int:
        return self._ref()

    def FMComposedPromptAddText(self, prompt, text) -> None:
        return None

    def FMLanguageModelSessionCreateFromSystemLanguageModel(self, model, text, tools, n) -> int:
        self.sessions.append(self._ref())
        return self.sessions[-1]

    def FMLanguageModelSessionRespond(self, session, prompt, options, user_info, callback) -> int:
        self.responds.append("plain")
        reply = b"plain reply"
        callback(StatusCode.SUCCESS, reply, len(reply), user_info)
        return self._ref()

    def FMLanguageModelSessionRespondWithSchema(
        self, session, prompt, schema, options, user_info, callback
    ) -> int:
        self.responds.append("schema")
        if self.rejects is None and not self.respond_invalid:
            callback(StatusCode.SUCCESS, self._ref(), user_info)
        else:
            callback(StatusCode.INVALID_SCHEMA, None, user_info)
        return self._ref()

    def FMGeneratedContentGetJSONString(self, content) -> int:
        return self._string(b'{"guided": true}')

    def FMSystemLanguageModelTokenCountForPrompt(self, model, prompt, user_info, callback) -> int:
        callback(StatusCode.SUCCESS, 5, None, user_info)
        return self._ref()

    def FMTaskCancel(self, task) -> None:
        return None


def _serve(monkeypatch: pytest.MonkeyPatch, native: _Native) -> _Native:
    monkeypatch.setattr(FoundationModelsLibrary, "load", classmethod(lambda cls: native))
    return native


_ALERT = minimal_bundle(typed_capability("write_budget_alert", "message"))
_NOTE = minimal_bundle(typed_capability("append_note", "note"))
_SEVERAL = minimal_bundle(
    typed_capability("write_budget_alert", "message"), typed_capability("append_note", "note")
)


def _complete(transport: AppleFoundationModelsTransport, bundle: Bundle) -> str:
    """One request as `request_emission` sends it: the bundle's format instruction, then the cycle."""
    instruction = format_instruction(bundle.output_schema, bundle.capabilities)
    messages = [
        Message(role=Role.system, content=instruction),
        Message(role=Role.user, content="what next?"),
    ]
    return asyncio.run(transport.complete(messages)).text


def test_rejected_schema_falls_back_at_setup(monkeypatch):
    """Fails without the dry run: the request would go to the native builder
    first, answered `invalid_schema`."""
    native = _serve(monkeypatch, _Native(rejects=_REJECTS))
    assert maps_cleanly(emission_json_schema(_ALERT.output_schema, _ALERT.capabilities))

    transport = AppleFoundationModelsTransport(bundle=_ALERT)

    assert _REJECTS in (transport.fallback_reason or "")
    built = len(native.built)
    assert _complete(transport, _ALERT) == "plain reply"
    assert native.responds == ["plain"]
    assert len(native.built) == built  # nothing native was built for the request


def test_a_schema_that_builds_stays_guided(monkeypatch):
    native = _serve(monkeypatch, _Native())

    transport = AppleFoundationModelsTransport(bundle=_ALERT)

    assert transport.fallback_reason is None
    assert _complete(transport, _ALERT) == '{"guided": true}'
    assert native.responds == ["schema"]


@pytest.mark.parametrize("rejects", [None, _REJECTS])
def test_the_dry_run_happens_once(monkeypatch, rejects):
    native = _serve(monkeypatch, _Native(rejects))

    transport = AppleFoundationModelsTransport(bundle=_ALERT)
    assert native.readbacks == 1  # at setup, before any request
    for _ in range(3):
        _complete(transport, _ALERT)

    assert native.readbacks == 1


@pytest.mark.parametrize(
    ("bundle", "rejects", "reason"),
    [(_ALERT, _REJECTS, _REJECTS), (_SEVERAL, None, "does not map cleanly")],
)
def test_the_reason_is_kept_and_logged(monkeypatch, caplog, bundle, rejects, reason):
    _serve(monkeypatch, _Native(rejects))
    caplog.set_level(logging.WARNING, logger="loom_apple_fm.transport")

    transport = AppleFoundationModelsTransport(bundle=bundle)

    assert reason in (transport.fallback_reason or "")
    assert [r.getMessage() for r in caplog.records if reason in r.getMessage()]


def test_a_clean_miss_needs_no_library(monkeypatch):
    def refuse(cls):
        raise AssertionError("the library was loaded")

    monkeypatch.setattr(FoundationModelsLibrary, "load", classmethod(refuse))

    transport = AppleFoundationModelsTransport(bundle=_SEVERAL)

    assert "does not map cleanly" in (transport.fallback_reason or "")


def test_a_missing_library_is_not_raised(monkeypatch):
    def missing(cls):
        raise OSError("no framework")

    monkeypatch.setattr(FoundationModelsLibrary, "load", classmethod(missing))

    transport = AppleFoundationModelsTransport(bundle=_ALERT)

    assert (transport.fallback_reason or "").startswith("OSError")


def test_other_bundles_schema_goes_plain(monkeypatch):
    native = _serve(monkeypatch, _Native())
    transport = AppleFoundationModelsTransport(bundle=_ALERT)
    built = len(native.built)

    _complete(transport, _NOTE)  # a request for a schema the dry run never saw

    assert native.responds == ["plain"]
    assert len(native.built) == built


def test_each_bundle_keeps_its_own_decision(monkeypatch):
    native = _serve(monkeypatch, _Native())
    guided = AppleFoundationModelsTransport(bundle=_ALERT)
    plain = AppleFoundationModelsTransport(bundle=_SEVERAL)

    _complete(guided, _ALERT)
    _complete(plain, _SEVERAL)
    _complete(guided, _ALERT)

    assert native.responds == ["schema", "plain", "schema"]


@pytest.mark.parametrize("rejects", [None, _REJECTS])
def test_the_dry_run_lets_go_of_its_schema(monkeypatch, rejects):
    native = _serve(monkeypatch, _Native(rejects))

    AppleFoundationModelsTransport(bundle=_ALERT)

    assert native.schemas
    assert [native.released.count(ref) for ref in native.schemas] == [1] * len(native.schemas)


def test_dry_run_and_request_build_alike(monkeypatch):
    native = _serve(monkeypatch, _Native())
    transport = AppleFoundationModelsTransport(bundle=_ALERT)
    setup = list(native.built)

    _complete(transport, _ALERT)

    assert setup and native.built[len(setup) :] == setup  # the same names, root and nested


@pytest.mark.parametrize(
    "error", [AttributeError("FMGenerationSchemaCreate"), ctypes.ArgumentError("argument 3")]
)
def test_a_raising_build_falls_back(monkeypatch, error):
    native = _serve(monkeypatch, _Native(build_error=error))

    transport = AppleFoundationModelsTransport(bundle=_ALERT)  # nothing is raised

    assert (transport.fallback_reason or "").startswith(type(error).__name__)
    assert _complete(transport, _ALERT) == "plain reply"
    assert native.responds == ["plain"]


def test_a_refused_schema_stays_plain(monkeypatch, caplog):
    native = _serve(monkeypatch, _Native(respond_invalid=True))
    transport = AppleFoundationModelsTransport(bundle=_ALERT)
    assert transport.fallback_reason is None  # the dry run took it

    assert _complete(transport, _ALERT) == "plain reply"  # retried, not raised
    assert native.responds == ["schema", "plain"]
    assert len(native.sessions) == 2  # the retry has a session the refusal never touched
    assert "invalid_schema" in (transport.fallback_reason or "")
    assert "invalid_schema" in caplog.text

    native.respond_invalid = False  # the device would take it now: the decision stays
    _complete(transport, _ALERT)
    assert native.responds == ["schema", "plain", "plain"]


def test_a_bundle_is_required():
    with pytest.raises(TypeError, match="bundle"):
        AppleFoundationModelsTransport()  # type: ignore[call-arg]


def test_real_builder_keeps_guided(built_library):
    assert AppleFoundationModelsTransport(bundle=_ALERT).fallback_reason is None


def test_real_reject_path_frees_cleanly(built_library, monkeypatch):
    raw = built_library.raw

    def undefined_reference(library, schema, *, name):
        root = raw.FMGenerationSchemaCreate(name.encode(), None)
        prop = raw.FMGenerationSchemaPropertyCreate(b"x", None, b"Undefined", False)
        raw.FMGenerationSchemaAddProperty(root, prop)
        raw.FMRelease(prop)
        return root

    monkeypatch.setattr(_schema, "build_generation_schema", undefined_reference)

    transport = AppleFoundationModelsTransport(bundle=_ALERT)

    assert "undefined references" in (transport.fallback_reason or "")
