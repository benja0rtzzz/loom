"""Filesystem-poll connector — the first concrete ``Adapter``.

``transport: native``, in-process, no auth (``AuthType.none`` enforced at
construction — defers the vault). Polls a directory, turns each matching
file into a raw record ``{path, name, stem, ext, content, size, mtime}``
and hands it to :class:`~loom.adapters.gate.NormalizeGate` — no keystone
construction here, only raw-record shaping. ``mtime`` is an ISO-8601 UTC
string so ``timestamp_from``/``identity`` can reference it like any field.

``options.format``: ``"text"`` (default, unchanged) keeps ``content`` as the
raw file text; ``"json"`` additionally lands the parsed structure under a
new ``data`` key rather than replacing ``content`` — so a declarative field
can reach either the raw text or the parsed structure (``$.content`` /
``$.data.to``) without losing the other. No connector-default/bundle-override
merge rule yet (no second call site) — ``AdapterConfig.normalize`` is the spec.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..contracts.adapter import Adapter, AdapterConfig, AuthType, SkippedRecord
from ..contracts.envelope import Envelope
from .gate import GateRejection, NormalizeGate, _Path, content_id

__all__ = ["FilesystemPollAdapter"]

_DEFAULT_PATTERN = "*.md"
_DEFAULT_FORMAT = "text"
_FORMATS = frozenset({"text", "json"})

_log = logging.getLogger(__name__)


class FilesystemPollAdapter(Adapter):
    """Polls ``options["path"]`` for files matching ``options["pattern"]``
    (default ``*.md``) and yields one Envelope per matching file.

    ``options``:
        - ``path`` (required) — directory to scan.
        - ``pattern`` (optional, default ``"*.md"``) — glob pattern, per
          ``Path.glob``.
        - ``recursive`` (optional, default ``False``) — use ``Path.rglob``
          instead of ``Path.glob``.
        - ``format`` (optional, default ``"text"``) — ``"text"`` leaves
          ``content`` as the raw file text (unchanged behavior); ``"json"``
          additionally parses it and lands the result under a new ``data``
          key (module docstring). Any other value raises at construction.
        - ``stream_from`` — required exactly when ``config.streams`` is
          declared: a JSONPath (the ``timestamp_from``/``type_from`` convention)
          resolved against each raw record to pick its stream name, routing it
          to that stream's own ``NormalizeGate`` (``source`` stamped
          ``"<adapter>.<stream>"``); an unresolved or undeclared name yields a
          ``SkippedRecord`` instead of an Envelope. Refused when ``streams`` is
          empty — today's single-gate path, unchanged.

    A file that can't be read or decoded — or, under ``format: "json"``,
    can't be parsed — is logged and skipped — the same "one bad record never
    stalls a poll cycle" posture ``GateRejection`` already documents at the
    gate.
    """

    def __init__(self, config: AdapterConfig) -> None:
        if config.auth.type is not AuthType.none:
            raise ValueError(
                f"adapter '{config.name}': FilesystemPollAdapter supports no auth "
                f"(defers the vault); got auth.type='{config.auth.type.value}'"
            )
        path = config.options.get("path")
        if not path:
            raise ValueError(
                f"adapter '{config.name}': FilesystemPollAdapter requires options.path"
            )
        fmt = config.options.get("format", _DEFAULT_FORMAT)
        if fmt not in _FORMATS:
            raise ValueError(
                f"adapter '{config.name}': unknown options.format {fmt!r}; "
                f"expected one of {sorted(_FORMATS)}"
            )
        self.config = config
        self._root = Path(path).expanduser()
        self._pattern: str = config.options.get("pattern", _DEFAULT_PATTERN)
        self._recursive: bool = bool(config.options.get("recursive", False))
        self._format: str = fmt
        # One gate per declared stream, each stamping `source` as
        # "<adapter>.<stream>", routed per record by `options.stream_from`
        # (contracts requires it exactly when `streams` is declared); otherwise
        # today's single gate, unchanged.
        if config.streams:
            stream_from = config.options.get("stream_from")
            if not stream_from:
                raise ValueError(
                    f"adapter '{config.name}': FilesystemPollAdapter requires "
                    "options.stream_from when streams are declared"
                )
            self._stream_from: _Path | None = _Path(
                stream_from, context=f"adapter '{config.name}' options.stream_from"
            )
            self._gates: dict[str, NormalizeGate] = {
                name: NormalizeGate(config, normalize=s.normalize, source=f"{config.name}.{name}")
                for name, s in config.streams.items()
            }
            self._gate = None
        else:
            self._stream_from = None
            self._gates = {}
            self._gate = NormalizeGate(config)

    # --- Adapter lifecycle -----------------------------------------------------

    async def discover(self) -> dict[str, Any]:
        """Static declaration today — the catalog is bundle-pinned (ADR-noted
        "discovered field-schema snapshot, pinned to revision" pattern already
        used by every example bundle); a live directory scan to *infer* a
        schema is future work, not needed for this connector's DoD."""
        return dict(self.config.catalog)

    async def healthcheck(self) -> bool:
        return self._root.is_dir()

    async def fetch(self) -> AsyncIterator[Envelope | SkippedRecord]:
        if not self._root.is_dir():
            _log.warning("adapter '%s': path %s is not a directory", self.config.name, self._root)
            return
        glob = self._root.rglob if self._recursive else self._root.glob
        for file_path in sorted(p for p in glob(self._pattern) if p.is_file()):
            record = self._read_record(file_path)
            if record is None:
                continue
            if self._gates:
                stream_name = self._stream_from.resolve(record)
                gate = self._gates.get(stream_name) if isinstance(stream_name, str) else None
                if gate is None:
                    yield SkippedRecord(
                        stream=stream_name if isinstance(stream_name, str) else "",
                        record_id=content_id(record),
                    )
                    continue
            else:
                gate = self._gate
            try:
                yield gate.normalize(record)
            except GateRejection as exc:
                _log.warning(
                    "adapter '%s': record for %s rejected by the gate: %s",
                    self.config.name, file_path, exc,
                )

    # --- internal ----------------------------------------------------------------

    def _read_record(self, file_path: Path) -> dict[str, Any] | None:
        try:
            stat = file_path.stat()
            content = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            _log.warning("adapter '%s': skipping unreadable file %s: %s", self.config.name, file_path, exc)
            return None
        record: dict[str, Any] = {
            "path": str(file_path),
            "name": file_path.name,
            "stem": file_path.stem,
            "ext": file_path.suffix.lstrip("."),
            "content": content,
            "size": stat.st_size,
            "mtime": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        }
        if self._format == "json":
            try:
                record["data"] = json.loads(content)
            except json.JSONDecodeError as exc:
                _log.warning(
                    "adapter '%s': skipping unparseable JSON file %s: %s", self.config.name, file_path, exc
                )
                return None
        return record
