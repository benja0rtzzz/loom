"""Reads the JUnit XML files a test suite already wrote (pytest `--junitxml`) in `--dir`.

It runs no suite and writes nothing. Stateless: each read emits the whole directory, and the
same files give the same keys and times, so a re-read adds nothing the store lacks.

Streams (key in brackets), `timestamp` the suite's own start time (the file's mtime when none):
- runs [file]: file, timestamp, tests, passed, failed, skipped, errors, duration (seconds; the
  testcases' sum when the suite states none).
- failures [file, test]: file, test, outcome (failed or error), message and detail (cut at 2000
  characters), timestamp.
- unreadable [file]: file, reason, timestamp (the file's mtime): a file that is truncated or no
  JUnit report, never read as a pass. An empty directory yields nothing; a missing one exits 1.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

_CUT = 2000
_OUTCOMES = (("failure", "failed"), ("error", "error"), ("skipped", "skipped"))
_RUNS = {"file": "string", "timestamp": "string", "tests": "integer", "passed": "integer", "failed": "integer",
         "skipped": "integer", "errors": "integer", "duration": "number"}
_FAILURES = {"file": "string", "test": "string", "outcome": "string", "message": "string",
             "detail": "string", "timestamp": "string"}
_UNREADABLE = {"file": "string", "reason": "string", "timestamp": "string"}


class TapError(Exception):
    """The read cannot be trusted: exit 1, nothing on stdout."""


def _schema(stream: str, key: list[str], fields: dict[str, str]) -> dict[str, Any]:
    properties = {name: {"type": kind} for name, kind in fields.items()}
    properties["timestamp"] = {"type": ["string", "null"], "format": "date-time"}
    return {"type": "SCHEMA", "stream": stream, "key_properties": key,
            "schema": {"type": "object", "properties": properties}}


def _utc(moment: datetime) -> str:
    if moment.tzinfo is None:  # a naive time is the writing machine's own
        moment = moment.astimezone()
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _mtime(path: Path) -> str | None:
    try:
        return _utc(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
    except OSError:
        return None


def _timestamp(suites: list[ElementTree.Element], path: Path) -> str | None:
    try:
        return _utc(datetime.fromisoformat(suites[0].get("timestamp", "")))
    except ValueError:
        return _mtime(path)


def _read(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(run record, failure records) of one file; ValueError when it is not a whole JUnit report."""
    try:
        root = ElementTree.parse(path).getroot()
    except (ElementTree.ParseError, OSError) as exc:
        raise ValueError(str(exc)) from None
    suites = [root] if root.tag == "testsuite" else [s for s in root if s.tag == "testsuite"]
    if not suites:
        raise ValueError("no testsuite element")
    stamp, failures, counts = _timestamp(suites, path), [], Counter()
    for case in root.iter("testcase"):
        outcome, node = next(((o, n) for tag, o in _OUTCOMES if (n := case.find(tag)) is not None), ("passed", None))
        counts[outcome] += 1
        if outcome in ("failed", "error"):
            name = "::".join(p for p in (case.get("classname"), case.get("name")) if p)
            failures.append({"file": path.name, "test": name, "outcome": outcome, "timestamp": stamp,
                             "message": (node.get("message") or "")[:_CUT], "detail": (node.text or "")[:_CUT]})
    times = [s.get("time") for s in suites]
    seconds = times if None not in times else [c.get("time") or 0 for c in root.iter("testcase")]
    run = {"file": path.name, "timestamp": stamp, "tests": sum(counts.values()), "passed": counts["passed"],
           "failed": counts["failed"], "skipped": counts["skipped"], "errors": counts["error"],
           "duration": round(sum(float(s) for s in seconds), 6)}
    return run, failures


def collect(directory: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        raise TapError(f"results directory not found: {directory}")
    runs, failures, unreadable = [], [], []
    for path in sorted(directory.glob("*.xml")):
        try:
            run, found = _read(path)
        except ValueError as exc:
            print(f"loom-tap-suite-results: unreadable {path.name}: {exc}", file=sys.stderr)
            record = {"file": path.name, "reason": str(exc), "timestamp": _mtime(path)}
            unreadable.append({"type": "RECORD", "stream": "unreadable", "record": record})
            continue
        runs.append({"type": "RECORD", "stream": "runs", "record": run})
        failures += [{"type": "RECORD", "stream": "failures", "record": f} for f in found]
    return [_schema("runs", ["file"], _RUNS), _schema("failures", ["file", "test"], _FAILURES),
            _schema("unreadable", ["file"], _UNREADABLE), *runs, *failures, *unreadable]


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loom-tap-suite-results")
    parser.add_argument("--dir", required=True, type=Path, help="the directory holding the suite's JUnit XML files")
    args = parser.parse_args(argv)
    try:
        messages = collect(args.dir)
    except TapError as exc:
        print(f"loom-tap-suite-results: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write("".join(json.dumps(m) + "\n" for m in messages))
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
