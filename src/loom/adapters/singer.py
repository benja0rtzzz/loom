"""Singer transport: launch a tap subprocess, read its SCHEMA/RECORD/STATE
stream, feed the normalize gate — the engine side of ``transport: singer``.

A tap is a separate process emitting Singer-style messages (``SCHEMA`` /
``RECORD`` / ``STATE``) as JSON lines on stdout; ``src/loom`` depends on the
*protocol*, not any tap codebase (CLAUDE.md, process-isolated components).

``SingerAdapter`` spawns the tap once per ``fetch()`` call — one subprocess per
cycle, matching ``run_cycle``'s on-demand model (governor ruling,
2026-08-01); a long-running ``--stream`` tap is a separate, unbuilt concern.
STATE persists to an adapter-local JSON file, not a new storage-seam table
(an open question, resolved this way to avoid schema-touching machinery for
a bookmark). A declared ``auth`` resolves through ``loom.secrets`` and
reaches the subprocess as an ephemeral ``--config`` file, never argv or an
env var (``fetch``'s own docstring below has why).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import AsyncIterator, Iterable, Iterator
from pathlib import Path
from typing import Any

from ..contracts.adapter import Adapter, AdapterConfig, AuthType, SkippedRecord, Transport
from ..contracts.envelope import Envelope
from ..secrets.resolver import SecretResolutionError, write_ephemeral_auth_config
from .gate import GateRejection, NormalizeGate, content_id

__all__ = ["SingerAdapter", "iter_singer_records"]

_log = logging.getLogger(__name__)

_DEFAULT_STATE_DIR = Path(".loom") / "singer-state"


# --- message parsing (shared by the reader function and the adapter) --------------


def _iter_singer_messages(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Parse each non-blank line as JSON (invalid JSON raises — a tap emitting
    garbage on stdout is broken, not ignorable) and yield the message objects,
    silently skipping any line whose JSON is not itself a message (not a dict,
    or lacking a 'type') — the same tolerance ``iter_singer_records`` has always
    documented, just factored so a caller (``SingerAdapter.fetch``) can inspect
    every message type in one parse pass, not just RECORD."""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if not isinstance(message, dict) or "type" not in message:
            continue
        yield message


def _records_from_messages(
    messages: Iterable[dict[str, Any]], stream: str | None = None
) -> Iterator[dict[str, Any]]:
    for message in messages:
        if message.get("type") != "RECORD":
            continue
        if stream is not None and message.get("stream") != stream:
            continue
        record = message.get("record")
        if not isinstance(record, dict):
            raise ValueError(f"RECORD message without an object 'record': {message!r}"[:200])
        yield record


def _record_items(messages: Iterable[dict[str, Any]]) -> Iterator[tuple[str | None, dict[str, Any]]]:
    """Like `_records_from_messages`, but keeps each RECORD's own `stream` name
    alongside its payload instead of filtering by it -- the per-record routing
    `SingerAdapter.fetch` needs when the adapter declares `streams`."""
    for message in messages:
        if message.get("type") != "RECORD":
            continue
        record = message.get("record")
        if not isinstance(record, dict):
            raise ValueError(f"RECORD message without an object 'record': {message!r}"[:200])
        yield message.get("stream"), record


def _latest_state(messages: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """The last STATE message's ``value`` object, or ``None`` if the tap never
    emitted one this run. Singer taps re-emit their whole bookmark each time,
    so only the last one (not a merge of all of them) is the current state."""
    latest: dict[str, Any] | None = None
    for message in messages:
        if message.get("type") != "STATE":
            continue
        value = message.get("value")
        if isinstance(value, dict):
            latest = value
    return latest


def iter_singer_records(lines: Iterable[str], stream: str | None = None) -> Iterator[dict[str, Any]]:
    """Yield each ``RECORD`` message's ``record`` payload, optionally filtered to one
    ``stream``. Non-RECORD messages (SCHEMA, STATE, ...) are skipped; a line that is
    not JSON raises — a tap emitting garbage on stdout is broken, not ignorable.

    The ``isinstance`` checks below tolerate a tap subprocess's raw stdout — a
    boundary this reader does not control (CLAUDE.md "tolerate at the boundary");
    not scar tissue."""
    yield from _records_from_messages(_iter_singer_messages(lines), stream=stream)


# --- the adapter -------------------------------------------------------------------


class SingerAdapter(Adapter):
    """Launches ``options["command"]`` as a subprocess once per ``fetch()`` call,
    reads its stdout Singer message stream, feeds every ``RECORD`` (optionally
    filtered to one ``stream``) through the normalize gate, and persists the
    last ``STATE`` message so the next cycle's tap invocation can resume.

    ``options``:
        - ``command`` (required) — ``list[str]`` argv used to launch the tap.
          Loom never imports a tap; the only contract is the Singer stdio
          protocol (CLAUDE.md).
        - ``stream`` (optional) — filter ``RECORD``s to one Singer stream name.
          Refused alongside ``config.streams``: one way to select.
        - ``state_path`` (optional) — override for where the last ``STATE``
          message is persisted; default ``.loom/singer-state/<adapter-name>.json``
          (or ``<state_dir>/<adapter-name>.json`` when a caller supplies
          ``state_dir``, e.g. `core.__main__` scoping it per bundle).

    ``config.streams`` (ADR 0001 §7), when declared, routes every ``RECORD`` by its own
    ``stream`` key to one ``NormalizeGate`` per declared name, stamping each
    Envelope's ``source`` as ``"<adapter>.<stream>"``; a ``RECORD`` naming an
    undeclared stream yields a ``SkippedRecord`` instead — one subprocess launch
    either way, never per stream. Empty ``config.streams`` keeps the single-gate,
    optionally ``stream``-filtered path above, unchanged.

    A non-``none`` ``config.auth`` resolves via ``loom.secrets`` and reaches
    the tap as a fresh 0600 temp file passed ``--config <path>``, deleted
    right after the subprocess exits — never appended to ``argv`` itself, and
    never an env var (a live reproduction found singer-sdk's env-config
    parser flattens tap-gmail's nested OAuth keys, so env-only delivery
    silently resolves to nothing for that tap). Resolution failure logs and
    yields nothing for this call — it degrades this adapter, not the whole
    cycle, the same tolerance already applied to subprocess launch failure
    below.

    Subprocess failure (launch error, non-zero exit) is a trust boundary:
    logged and tolerated, never raised — whatever the tap emitted before
    failing is still processed, since a partial cycle beats none. A malformed
    Singer message or a record the gate refuses is a different question (see
    ``iter_singer_records``'s and ``NormalizeGate``'s own docstrings for which
    of those raise vs. log-and-skip); this adapter does not patch around either.
    """

    def __init__(self, config: AdapterConfig, *, state_dir: Path | None = None) -> None:
        if config.transport is not Transport.singer:
            raise ValueError(
                f"adapter '{config.name}': SingerAdapter requires transport 'singer'; "
                f"got '{config.transport.value}'"
            )
        command = config.options.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
            raise ValueError(
                f"adapter '{config.name}': SingerAdapter requires options.command "
                "(a non-empty list[str] argv)"
            )
        self.config = config
        self._command: list[str] = list(command)
        self._stream: str | None = config.options.get("stream")
        state_path = config.options.get("state_path")
        self._state_path = (
            Path(state_path).expanduser()
            if state_path
            else (state_dir if state_dir is not None else _DEFAULT_STATE_DIR) / f"{config.name}.json"
        )
        # One gate per declared stream, keyed by Singer's own RECORD.stream
        # name, each stamping `source` as "<adapter>.<stream>"; otherwise today's
        # single gate, unchanged.
        self._gates: dict[str, NormalizeGate] = {
            name: NormalizeGate(config, normalize=s.normalize, source=f"{config.name}.{name}")
            for name, s in config.streams.items()
        }
        self._gate = NormalizeGate(config) if not config.streams else None

    # --- Adapter lifecycle -----------------------------------------------------

    async def discover(self) -> dict[str, Any]:
        """Static declaration today, same convention as ``FilesystemPollAdapter``
        — the catalog is bundle-pinned, not derived from a live SCHEMA message."""
        return dict(self.config.catalog)

    async def healthcheck(self) -> bool:
        exe = self._command[0]
        return shutil.which(exe) is not None or Path(exe).expanduser().is_file()

    async def fetch(self) -> AsyncIterator[Envelope | SkippedRecord]:
        argv = list(self._command)
        if self._state_path.exists():
            argv.extend(["--state", str(self._state_path)])

        auth_config_path: Path | None = None
        if self.config.auth.type is not AuthType.none:
            try:
                auth_config_path = write_ephemeral_auth_config(self.config.auth)
            except SecretResolutionError as exc:
                # Resolution failure degrades THIS adapter, not the cycle --
                # same trust-boundary tolerance as a launch failure below,
                # just one step earlier.
                _log.warning(
                    "adapter '%s': secret resolution failed, adapter yields nothing "
                    "this cycle: %s",
                    self.config.name,
                    exc,
                )
                return
            argv.extend(["--config", str(auth_config_path)])

        # The ephemeral config file only needs to survive the subprocess's own
        # lifetime -- `communicate()` below awaits full exit before this
        # `finally` runs, so cleanup is deterministic, not GC/aclose()-dependent.
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as exc:
                _log.warning(
                    "adapter '%s': tap subprocess %r failed to launch: %s", self.config.name, argv, exc
                )
                return

            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                _log.warning(
                    "adapter '%s': tap subprocess %r exited %s: %s",
                    self.config.name,
                    argv,
                    proc.returncode,
                    stderr.decode("utf-8", errors="replace").strip(),
                )
                # Fall through: process whatever it emitted before failing anyway —
                # a partial cycle beats none (Watch: subprocess failure never crashes
                # the cycle).
        finally:
            if auth_config_path is not None:
                auth_config_path.unlink(missing_ok=True)

        lines = stdout.decode("utf-8", errors="replace").splitlines()
        messages = list(_iter_singer_messages(lines))

        if self._gates:
            for stream_name, record in _record_items(messages):
                # A tap is a trust boundary: a non-string `stream` is a skip, never a
                # crash (same guard as the native path, `filesystem.py`).
                named = stream_name if isinstance(stream_name, str) else None
                gate = self._gates.get(named) if named is not None else None
                if gate is None:
                    yield SkippedRecord(stream=named or "", record_id=content_id(record))
                    continue
                try:
                    yield gate.normalize(record)
                except GateRejection as exc:
                    _log.warning(
                        "adapter '%s': tap record rejected by the gate: %s", self.config.name, exc
                    )
        else:
            for record in _records_from_messages(messages, stream=self._stream):
                try:
                    yield self._gate.normalize(record)
                except GateRejection as exc:
                    _log.warning(
                        "adapter '%s': tap record rejected by the gate: %s", self.config.name, exc
                    )

        state = _latest_state(messages)
        if state is not None:
            self._persist_state(state)

    # --- internal ----------------------------------------------------------------

    def _persist_state(self, state: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(self._state_path)  # atomic on POSIX
