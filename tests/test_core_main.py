"""`python -m loom.core` startup wiring: the transport probe runs
once, right after `build_transport`, and a probe failure exits non-zero with
the probe's own message — before `run_cycle` (and so before any reasoning)
ever starts. The probe/transport internals are `test_inference.py`'s job;
this only checks the CLI wires them together correctly. `--now` argv-parsing
and pass-through to `run_cycle` lives here too, same file the
brief names as this connector's existing home. So does the default secret
backend reaching webhook delivery, and the report's delivery lines.
"""

from __future__ import annotations

import json
import warnings
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence

import httpx
import pytest

from loom.config import load_bundle
from loom.contracts import ApprovalMode, NotificationChannel, NotificationTransport, PrincipalKind
from loom.core import loop
from loom.core.__main__ import _run, main
from loom.inference import ChatTransport, Completion, Message, TransportError
from loom.secrets import FileSecretBackend

from .test_core_loop import _FLAG_EMISSION, _ScriptedTransport, _delivery_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

BUNDLE = Path(__file__).resolve().parent / "bundles" / "bundle.reference.yaml"


def _loadable_bundle():
    # The real bundle's `merge_patrons` capability points at a handler
    # (`loom_example.actions:merge_patrons`) that isn't implemented in this
    # repo yet — same substitution `test_core_loop.py::_real_capability`
    # already established: keep only the one capability with a real handler
    # so `Registry(bundle)` construction doesn't fail on an unrelated gap.
    # This unit's DoD is the probe wiring, not capability registration.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # total_loans_all_time is logged, not referenced
        bundle = load_bundle(str(BUNDLE))
    (append_note,) = [c for c in bundle.capabilities if c.method == "append_note"]
    real_cap = append_note.model_copy(update={"approval": ApprovalMode.auto})
    return bundle.model_copy(update={"capabilities": [real_cap]})


class _StubTransport(ChatTransport):
    """Records whether `probe()`/`complete()` ran; `probe()` optionally fails."""

    def __init__(self, *, probe_error: str | None = None) -> None:
        self.probe_error = probe_error
        self.probed = False
        self.completed = False

    async def probe(self) -> None:
        self.probed = True
        if self.probe_error:
            raise TransportError(self.probe_error)

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: float | None = None,
    ) -> Completion:
        self.completed = True
        return Completion(text="{}")


async def test_run_nonzero_on_probe_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # SqliteStorageBackend's default path is cwd-relative
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: _loadable_bundle())
    stub = _StubTransport(probe_error="codex-cli 0.1.0 found, 0.144.1+ required")
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg, **_: stub)

    code = await _run(str(BUNDLE))

    assert code == 1
    assert stub.probed
    assert not stub.completed  # never reached run_cycle / reasoning
    err = capsys.readouterr().err
    assert "transport probe failed" in err
    assert "0.144.1+ required" in err  # the probe's own message, not a generic one


async def test_run_zero_when_probe_passes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: _loadable_bundle())
    stub = _StubTransport()
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg, **_: stub)

    code = await _run(str(BUNDLE))

    assert stub.probed
    assert code == 0


# --- webhook secret resolution + delivery reporting (ADR 0008 §2) --------------

_SECRET_REF = "vault://webhook/token"


def _secret_webhook_bundle():
    """`test_core_loop`'s two-channel 'flagged' bundle, its webhook carrying
    `secret_ref` — the shape the entrypoint used to leave unresolved."""
    return _delivery_bundle(
        secrets={"namespaces": ["webhook"]},
        notification_channels={
            "console": NotificationChannel(transport=NotificationTransport.stdout),
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook,
                target="https://hooks.example/ops",
                secret_ref=_SECRET_REF,
            ),
        },
    )


def _wire_entrypoint(tmp_path, monkeypatch, handler) -> None:
    """Run the real `run_cycle` under `_run`, injecting only a mock HTTP
    client — whatever `secrets=` the entrypoint passes reaches delivery
    untouched, so dropping it there is what these tests catch."""
    monkeypatch.chdir(tmp_path)  # storage and FileSecretBackend default to cwd-relative paths
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: _secret_webhook_bundle())
    monkeypatch.setattr(
        "loom.core.__main__.build_transport",
        lambda cfg, **_: _ScriptedTransport([json.dumps(_FLAG_EMISSION)]),
    )
    real_run_cycle = loop.run_cycle

    async def run_cycle_with_mock_http(*args, **kwargs):
        assert "http_client" not in kwargs  # the entrypoint never injects one itself
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return await real_run_cycle(*args, **kwargs)

    monkeypatch.setattr("loom.core.__main__.run_cycle", run_cycle_with_mock_http)


async def test_run_resolves_webhook_secret(
    tmp_path, monkeypatch, capsys
):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    _wire_entrypoint(tmp_path, monkeypatch, handler)
    FileSecretBackend().put(_SECRET_REF, "s3cr3t")  # seeds ./.loom/secrets, the default store

    code = await _run("bundle.yaml")

    assert code == 0
    assert len(seen) == 1
    assert seen[0].headers["authorization"] == "Bearer s3cr3t"
    out = capsys.readouterr().out
    assert "delivery flagged -> ops (webhook): ok" in out
    assert "delivery flagged -> console (stdout): ok" in out
    assert "s3cr3t" not in out  # the resolved material never reaches the report


@pytest.mark.parametrize(
    ("status", "seed_secret", "expected_error"),
    [
        (500, True, "500"),  # the POST itself failed
        (200, False, "no secret stored"),  # the secret never resolved, no POST sent
    ],
)
async def test_run_reports_a_failed_delivery(
    tmp_path, monkeypatch, capsys, status, seed_secret, expected_error
):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status)

    _wire_entrypoint(tmp_path, monkeypatch, handler)
    if seed_secret:
        FileSecretBackend().put(_SECRET_REF, "s3cr3t")

    code = await _run("bundle.yaml")

    assert code == 0  # a failed channel degrades delivery, never the cycle
    assert len(seen) == (1 if seed_secret else 0)
    out = capsys.readouterr().out
    (line,) = [ln for ln in out.splitlines() if "delivery flagged -> ops" in ln]
    assert "(webhook): FAILED: " in line
    assert expected_error in line
    assert "delivery flagged -> console (stdout): ok" in out


def _fake_cycle_result() -> SimpleNamespace:
    """Duck-typed stand-in for `CycleResult` — `_report` only reads
    attributes off it, so a namespace with the same shape is enough to
    isolate `--now` pass-through from `run_cycle`'s own internals (those are
    `test_core_loop.py`'s job)."""
    return SimpleNamespace(
        consumed=0,
        skips=[],
        objective_status={},
        reasoned=False,
        emission=None,
        emission_errors=[],
        executions=[],
        notifications=[],
        deliveries=[],
        limits=SimpleNamespace(tripped=False, reason=None),
        served=False,
        reaped=(),
    )


def test_report_names_skipped_streams(capsys):
    # A skip is never silent, and the CLI's report is where a person
    # running one cycle sees it. Fails if `_report` stops printing the skips.
    from loom.core.__main__ import _report
    from loom.storage import SkipRecord

    result = _fake_cycle_result()
    result.skips = [
        SkipRecord(adapter="anki", stream="leeches", count=4, first_record_id="abc123"),
        SkipRecord(adapter="anki", stream="", count=1, first_record_id="def456"),
    ]

    _report("bundle.yaml", result)

    out = capsys.readouterr().out
    assert "skipped: 4 record(s) of undeclared stream 'anki.leeches' (first record id abc123)" in out
    assert "skipped: 1 record(s) of adapter 'anki' naming no stream (first record id def456)" in out


def test_report_no_skip_line(capsys):
    from loom.core.__main__ import _report

    _report("bundle.yaml", _fake_cycle_result())

    assert "skipped" not in capsys.readouterr().out


def test_report_names_served_and_reaped(capsys):
    from loom.core.__main__ import _report

    result = _fake_cycle_result()
    result.served, result.reaped = True, ("a1b2c3",)

    _report("bundle.yaml", result)

    out = capsys.readouterr().out
    assert "served: nothing is active" in out and "reaped child a1b2c3" in out


_PINNED = datetime(2026, 8, 13, 20, 0, 0, tzinfo=timezone.utc)


# Flag absent must be byte-identical to before `--now` existed: `now` reaches
# `run_cycle` as `None`, same as every call site that calls `_run(path)` bare.
@pytest.mark.parametrize(("call", "now"), [({"now": _PINNED}, _PINNED), ({}, None)],
                         ids=["pinned", "absent"])
async def test_run_threads_now(tmp_path, monkeypatch, call, now):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: _loadable_bundle())
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg, **_: _StubTransport())
    seen = {}

    async def fake_run_cycle(*args, **kwargs):
        seen["now"] = kwargs.get("now")
        return _fake_cycle_result()

    monkeypatch.setattr("loom.core.__main__.run_cycle", fake_run_cycle)

    code = await _run(str(BUNDLE), **call)

    assert code == 0
    assert seen["now"] == now


async def test_heartbeat_actor_is_system(tmp_path, monkeypatch):
    # ADR 0003 §3: a heartbeat's actor is `system`; a condition reads it as `actor.kind`.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: _loadable_bundle())
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg, **_: _StubTransport())
    seen = {}

    async def fake_run_cycle(*args, **kwargs):
        seen["actor"] = kwargs["actor"]
        return _fake_cycle_result()

    monkeypatch.setattr("loom.core.__main__.run_cycle", fake_run_cycle)

    assert await _run(str(BUNDLE)) == 0
    assert seen["actor"].kind is PrincipalKind.system
    assert seen["actor"].id.startswith("cli-")


# Flag position doesn't matter: the parser assumes no order.
_NOW_ARGV = [
    ("flag-after", ["bundle.yaml", "--now", "2026-08-13T20:00:00+00:00"], _PINNED),
    ("flag-before", ["--now", "2026-08-13T18:50:00+00:00", "bundle.yaml"],
     datetime(2026, 8, 13, 18, 50, 0, tzinfo=timezone.utc)),
    ("absent", ["bundle.yaml"], None),
]


@pytest.mark.parametrize(
    ("argv", "now"), [c[1:] for c in _NOW_ARGV], ids=[c[0] for c in _NOW_ARGV]
)
def test_main_now_reaches_run(monkeypatch, argv, now):
    seen = {}

    async def fake_run(bundle_path, *, now=None):
        seen["bundle_path"] = bundle_path
        seen["now"] = now
        return 0

    monkeypatch.setattr("loom.core.__main__._run", fake_run)

    assert main(argv) == 0
    assert seen == {"bundle_path": "bundle.yaml", "now": now}


_BAD_ARGV = [
    # names the expected form, not a generic error
    ("now_naive", ["bundle.yaml", "--now", "2026-08-13T20:00:00"],
     ["timezone-naive", "UTC offset"]),
    ("now_not_a_time", ["bundle.yaml", "--now", "not-a-timestamp"], []),
    ("now_no_value", ["bundle.yaml", "--now"], ["--now requires a value"]),
    ("no_bundle_path", [], []),
    ("extra_positional", ["bundle.yaml", "extra.yaml"], []),
    # A typo'd `--now` (or any unknown `--flag`) must not fall through to the
    # positional branch and become the bundle path: a usage error, not a load error.
    ("unknown_flag", ["--noww", "bundle.yaml"], ["--noww"]),
]


@pytest.mark.parametrize(
    ("argv", "needles"), [c[1:] for c in _BAD_ARGV], ids=[c[0] for c in _BAD_ARGV]
)
def test_main_refuses_bad_argv(capsys, argv, needles):
    assert main(argv) == 2
    err = capsys.readouterr().err
    assert "usage:" in err
    for needle in needles:
        assert needle in err


def test_missing_model_key_warns_not_traces(tmp_path, capsys):
    from loom.contracts import InferenceConfig
    from loom.core.__main__ import _model_transport

    bundle = type("B", (), {"inference": InferenceConfig(
        provider="openai", model="m", endpoint="https://api.example.com/v1", secret_ref="vault://keys/missing")})()
    assert _model_transport(bundle, "loom api") is None
    assert "no transport available" in capsys.readouterr().err
