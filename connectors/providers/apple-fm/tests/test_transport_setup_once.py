"""`AppleFoundationModelsTransport._ensure_model` single-flights the native
setup call (`FMSystemLanguageModelCreate`) under a lock -- the previous unguarded
check-then-set let two concurrent `complete()` calls each run it. Pins the call count, never a
model answer: the stand-in below only counts and returns a sentinel ref,
it never touches `SystemLanguageModel`/`LanguageModelSession`.

Also pins that the chosen `use_case`/`guardrails` are the values that
reach the create call -- they
were accepted and exported but never threaded to any native call; setup
called `FMSystemLanguageModelGetDefault()` instead.
"""

from __future__ import annotations

import threading
import time

from minimal_bundle import minimal_bundle

from loom_apple_fm._bindings import FoundationModelsLibrary, Guardrails, UseCase
from loom_apple_fm.transport import AppleFoundationModelsTransport


class _CountingSetupLibrary:
    """Counting stand-in for the native setup call. `calls` records every
    `(use_case, guardrails)` argument pair `FMSystemLanguageModelCreate` is
    invoked with; a short sleep widens the race window a missing lock
    would need to double-call it. `FMSystemLanguageModelIsAvailable`
    always reports available so `_probe_sync` never reads the `reason`
    out-param.
    """

    def __init__(self, calls: list[tuple[int, int]]) -> None:
        self._calls = calls

        class _Raw:
            @staticmethod
            def FMSystemLanguageModelCreate(use_case, guardrails) -> int:
                calls.append((use_case, guardrails))
                time.sleep(0.05)
                return 999

            @staticmethod
            def FMSystemLanguageModelIsAvailable(model, reason_ptr) -> bool:
                return True

        self.raw = _Raw()


def test_setup_runs_once_under_concurrency(monkeypatch):
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        FoundationModelsLibrary, "load", classmethod(lambda cls: _CountingSetupLibrary(calls))
    )

    transport = AppleFoundationModelsTransport(bundle=minimal_bundle())
    threads = [threading.Thread(target=transport._probe_sync) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2)

    assert calls == [(UseCase.GENERAL, Guardrails.DEFAULT)]
    assert transport._model == 999


def test_setup_forwards_use_case_guardrails(monkeypatch):
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        FoundationModelsLibrary, "load", classmethod(lambda cls: _CountingSetupLibrary(calls))
    )

    transport = AppleFoundationModelsTransport(
        bundle=minimal_bundle(),
        use_case=UseCase.CONTENT_TAGGING,
        guardrails=Guardrails.PERMISSIVE_CONTENT_TRANSFORMATIONS,
    )
    transport._probe_sync()

    assert calls == [(UseCase.CONTENT_TAGGING, Guardrails.PERMISSIVE_CONTENT_TRANSFORMATIONS)]
