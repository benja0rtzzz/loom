"""The whole tap. One fixed stream ("widgets"), three records, a
`--state {"last_id": ...}` bookmark. Mirrors the fixture tap
`tests/test_singer_launcher.py` uses in the Loom core repo to exercise its
launcher, promoted here to a real installable package so `loom-tap-kit` and
new taps both have a working reference to copy or run against.

Emits Singer messages as one JSON object per stdout line: SCHEMA (once,
always, so `loom-tap-kit`'s ordering check has something to precede every
RECORD), RECORD per undelivered row, STATE once at the end if anything was
emitted. Exits 0 unless `--fail` is passed (for exercising a conformance
kit's own non-zero-exit handling, not part of an ordinary run).
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

STREAM = "widgets"

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "ts": {"type": "string", "format": "date-time"},
        "name": {"type": "string"},
    },
    "required": ["id", "ts", "name"],
}

RECORDS: list[dict[str, Any]] = [
    {"id": "1", "ts": "2026-07-01T00:00:00Z", "name": "alpha"},
    {"id": "2", "ts": "2026-07-02T00:00:00Z", "name": "beta"},
    {"id": "3", "ts": "2026-07-03T00:00:00Z", "name": "gamma"},
]


def _emit(message: dict[str, Any]) -> None:
    print(json.dumps(message), flush=True)


def _last_id_from_state(state_path: str | None) -> str | None:
    if not state_path:
        return None
    try:
        with open(state_path, encoding="utf-8") as f:
            return json.load(f).get("last_id")
    except FileNotFoundError:
        return None


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tap-example")
    parser.add_argument("--state", help="path to a JSON file with the last {'last_id': ...} bookmark")
    parser.add_argument("--fail", action="store_true", help="exit 1 after emitting output (test aid)")
    args = parser.parse_args(argv)

    last_id = _last_id_from_state(args.state)

    _emit({"type": "SCHEMA", "stream": STREAM, "schema": SCHEMA, "key_properties": ["id"]})

    emitted_id: str | None = None
    for record in RECORDS:
        if last_id is not None and record["id"] <= last_id:
            continue
        _emit({"type": "RECORD", "stream": STREAM, "record": record})
        emitted_id = record["id"]

    if emitted_id is not None:
        _emit({"type": "STATE", "value": {"last_id": emitted_id}})

    return 1 if args.fail else 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
