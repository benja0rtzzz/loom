"""Preflight probes — the consolidated, remediation-first startup gate: each
probe detects a problem and states the exact remediation, never fixes it
itself (no `uv sync`, no install, no subprocess package manager) —
materializing a missing dependency is separate, not-yet-built work, so an
absent extra is the expected common case here, not a probe failure to act on.

Every probe runs regardless of earlier failures, into one `PreflightReport`
— never first-failure-only. `ProbeResult` is the unit both this module and
future checklist points (storage/sqlite-vec, schema_version-vs-engine,
secret resolvability, API port — deferred) append to additively.

Reachable via `python -m loom.config --doctor <bundle>`; not yet wired into
`python -m loom.core` startup as a gate — `core/__main__.py` already runs
its own transport probe there, and adding this as a second gate risks
colliding with it rather than replacing it; unifying the two is future work.
"""

from __future__ import annotations

import importlib
import os
import platform
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..contracts.bundle import HOST_PROVIDER, HOST_TIMEZONE, Bundle

# Closed vocabulary: bundle-declared `inference.provider` -> the Loom-owned
# pyproject extra that materializes it. A provider absent here needs no
# Loom-materialized extra (its deps ship in core, or it's a bare-HTTP remote
# provider) — that is a pass, not a refusal; refusing an unknown declaration
# outright belongs to the separate materialize-side concern, not this
# probe's. Grows additively as new local providers land.
_PROVIDER_EXTRAS: dict[str, str] = {
    "mlx": "mlx",
}

# provider -> the module its extra actually installs, for the importability probe.
_PROVIDER_IMPORT_MODULE: dict[str, str] = {
    "mlx": "mlx_lm",
}

# provider -> the (platform.system(), platform.machine()) pair it requires.
_PROVIDER_PLATFORM_REQUIREMENT: dict[str, tuple[str, str]] = {
    "mlx": ("Darwin", "arm64"),
}

# Syntactically-valid bare model id: non-empty, starts/ends alnum, interior
# separators cover every real convention observed in tests/bundles/*.yaml —
# HF-style 'org/name', dotted/dashed versions ('gpt-4.1-mini'), and a
# namespaced device id ('foundation-models:on-device').
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._\-/:]*[A-Za-z0-9])?$")

_WEIGHT_GLOBS = ("*.safetensors", "*.bin", "*.gguf", "*.npz")


@dataclass(frozen=True)
class ProbeResult:
    """One probe's outcome. `remediation`, when set, is the exact next step
    (a shell command, verbatim where one applies) — never vague prose — so a
    failing report is directly actionable."""

    name: str
    ok: bool
    detail: str
    remediation: str | None = None


@dataclass(frozen=True)
class PreflightReport:
    """Every probe's outcome for one bundle, collected in a single pass —
    never first-failure-only."""

    results: list[ProbeResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results)

    @property
    def failures(self) -> list[ProbeResult]:
        return [r for r in self.results if not r.ok]

    def render(self) -> str:
        """Human-readable report: a summary line, then every probe, failures
        sorted first, remediation printed directly beneath its failure."""
        if not self.results:
            return "preflight: no probes applicable to this bundle"
        lines = [f"preflight: {len(self.failures)} failing / {len(self.results)} total"]
        for r in sorted(self.results, key=lambda r: (r.ok, r.name)):
            mark = "PASS" if r.ok else "FAIL"
            lines.append(f"  [{mark}] {r.name}: {r.detail}")
            if not r.ok and r.remediation:
                lines.append(f"         remediation: {r.remediation}")
        return "\n".join(lines)


def run_preflight(bundle: Bundle) -> PreflightReport:
    """Run every probe applicable to `bundle`, never short-circuiting on the
    first failure (checklist point 1's existing schema/semantic validation is
    assumed already passed — `run_preflight` takes a validated `Bundle`, not
    raw config)."""
    results: list[ProbeResult] = []
    results.extend(_probe_provider(bundle))
    results.append(_probe_model(bundle))
    results.extend(_probe_adapters(bundle))
    results.extend(_probe_timezones(bundle))
    return PreflightReport(results=results)


def _probe_provider(bundle: Bundle) -> list[ProbeResult]:
    """Checklist points 2 (extras materialized -> here, verified importable)
    and 3 (platform). Both are gated on the provider being in the closed
    vocabulary — a provider outside it (e.g. a remote provider, or 'local'
    paired with an on-device framework model) has nothing to probe here."""
    provider = bundle.inference.provider
    extra = _PROVIDER_EXTRAS.get(provider)
    if extra is None:
        return []
    results: list[ProbeResult] = []

    requirement = _PROVIDER_PLATFORM_REQUIREMENT.get(provider)
    if requirement is not None:
        want_system, want_machine = requirement
        got_system, got_machine = platform.system(), platform.machine()
        platform_ok = got_system == want_system and got_machine == want_machine
        results.append(
            ProbeResult(
                name=f"platform:{provider}",
                ok=platform_ok,
                detail=(
                    f"provider '{provider}' runs on this host ({got_system}/{got_machine})"
                    if platform_ok
                    else f"provider '{provider}' requires {want_system}/{want_machine}; "
                    f"this host is {got_system}/{got_machine}"
                ),
                remediation=(
                    None
                    if platform_ok
                    else f"provider '{provider}' is unsupported on this platform "
                    f"(needs {want_system}/{want_machine}); run Loom on that platform "
                    "or choose a different provider"
                ),
            )
        )

    module = _PROVIDER_IMPORT_MODULE.get(provider)
    if module is not None:
        importable = _can_import(module)
        results.append(
            ProbeResult(
                name=f"importable:{provider}",
                ok=importable,
                detail=(
                    f"'{module}' is importable"
                    if importable
                    else f"'{module}' is not installed (provider '{provider}' declared)"
                ),
                remediation=None if importable else f"uv sync --extra {extra}",
            )
        )
    return results


def _can_import(module_name: str) -> bool:
    try:
        importlib.import_module(module_name)
    except ImportError:
        return False
    return True


def _probe_model(bundle: Bundle) -> ProbeResult:
    """Checklist point 4: a local path exists and looks like a model dir
    (config.json + weights), or the id is syntactically valid. Provider-
    agnostic — dispatch is purely on what `inference.model` looks like.

    `inference.model` is optional only under `provider: host` (the host
    supplies the model, ADR 0012) — there's nothing local to resolve, with
    or without a label, so this probe passes without inspecting it."""
    name = "model:resolvable"
    if bundle.inference.provider == HOST_PROVIDER:
        return ProbeResult(
            name=name,
            ok=True,
            detail="provider 'host' supplies the model; nothing to resolve here",
        )
    model = bundle.inference.model
    assert model is not None  # required unless provider is 'host' (InferenceConfig's own check)
    looks_like_path = model.startswith(("/", "./", "../", "~")) or Path(
        model
    ).expanduser().exists()
    if not looks_like_path:
        if _MODEL_ID_RE.match(model):
            return ProbeResult(name=name, ok=True, detail=f"model id '{model}' is syntactically valid")
        return ProbeResult(
            name=name,
            ok=False,
            detail=f"model id '{model}' is not syntactically valid",
            remediation="use a bare model id (letters/digits plus ./-_:, no whitespace)",
        )

    path = Path(model).expanduser()
    if not path.exists():
        return ProbeResult(
            name=name,
            ok=False,
            detail=f"model path does not exist: {model}",
            remediation=f"point 'inference.model' at a real path, or fix the typo in '{model}'",
        )
    has_config = (path / "config.json").is_file()
    has_weights = path.is_dir() and any(any(path.glob(g)) for g in _WEIGHT_GLOBS)
    if not (path.is_dir() and has_config and has_weights):
        return ProbeResult(
            name=name,
            ok=False,
            detail=(
                f"model path '{model}' does not look like a model directory "
                "(expected a directory containing config.json + weight files)"
            ),
            remediation=f"point 'inference.model' at a directory with config.json + weights, not '{model}'",
        )
    return ProbeResult(name=name, ok=True, detail=f"model directory '{model}' resolves")


def _probe_adapters(bundle: Bundle) -> list[ProbeResult]:
    """Checklist point 5, declared-static half only: the watched path exists
    and is readable. Applies to any adapter declaring `options.path` (the
    convention `FilesystemPollAdapter` establishes) — an adapter without one
    has nothing static to probe here."""
    results: list[ProbeResult] = []
    for adapter in bundle.adapters:
        path = adapter.options.get("path")
        if not path:
            continue
        resolved = Path(path).expanduser()
        name = f"adapter:{adapter.name}:path"
        if not resolved.exists():
            results.append(
                ProbeResult(
                    name=name,
                    ok=False,
                    detail=f"adapter '{adapter.name}' watched path does not exist: {path}",
                    remediation=f"create '{resolved}', or fix options.path for adapter '{adapter.name}'",
                )
            )
            continue
        if not os.access(resolved, os.R_OK):
            results.append(
                ProbeResult(
                    name=name,
                    ok=False,
                    detail=f"adapter '{adapter.name}' watched path is not readable: {path}",
                    remediation=f"fix permissions on '{resolved}' (needs read access)",
                )
            )
            continue
        results.append(
            ProbeResult(name=name, ok=True, detail=f"adapter '{adapter.name}' watched path resolves")
        )
    return results


def _probe_timezones(bundle: Bundle) -> list[ProbeResult]:
    """The tz database the gate needs for an adapter's `normalize.source_timezone`,
    and the engine for a bundle's own named `timezone` (a calendar `period` is read
    in it; `host` names none to probe -- the host's zone is checked per cycle).
    The loader refuses a key the database lacks, but admits every key when there is
    no database at all (an environment fact); this probe reports that case."""
    results: list[ProbeResult] = []
    zone = bundle.timezone
    if zone is not None and zone != HOST_TIMEZONE:
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            results.append(
                ProbeResult(
                    name="bundle:timezone",
                    ok=False,
                    detail=f"bundle timezone {zone!r} does not resolve: this host has no "
                    "IANA tz database",
                    remediation="install one: the OS tzdata package, or `uv pip install tzdata`",
                )
            )
        else:
            results.append(
                ProbeResult(name="bundle:timezone", ok=True, detail=f"bundle timezone {zone!r} resolves")
            )
    for adapter in bundle.adapters:
        for label, spec, _ in adapter.recipes():
            key = spec.source_timezone
            if key is None:
                continue
            # A streamed recipe is named like its stored source, `<adapter>.<stream>` (ADR 0001 §7).
            who = f"{adapter.name}.{label}" if label else adapter.name
            name = f"adapter:{who}:source_timezone"
            try:
                ZoneInfo(key)
            except (ZoneInfoNotFoundError, ValueError, OSError):
                results.append(
                    ProbeResult(
                        name=name,
                        ok=False,
                        detail=f"adapter '{who}' source_timezone {key!r} does not "
                        "resolve: this host has no IANA tz database",
                        remediation="install one: the OS tzdata package, or `uv pip install tzdata`",
                    )
                )
                continue
            results.append(
                ProbeResult(
                    name=name, ok=True, detail=f"adapter '{who}' source_timezone {key!r} resolves"
                )
            )
    return results
