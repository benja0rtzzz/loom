"""``loom-tap-kit`` console script: run the conformance kit against a tap
command from the shell, no test file required — the quickstart path
(README.md). ``pytest`` remains the real mechanism (kit/README.md); this is
a thin convenience wrapper around ``assert_tap_conforms``.

Usage: ``loom-tap-kit -- <tap command...>``, e.g.
``loom-tap-kit -- tap-example``.
"""

from __future__ import annotations

import sys

from . import assert_tap_conforms


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        print("usage: loom-tap-kit -- <tap command...>", file=sys.stderr)
        return 2

    try:
        result = assert_tap_conforms(args)
    except AssertionError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    stream_count = len({m.get("stream") for m in result.messages_of_type("SCHEMA")})
    record_count = len(result.messages_of_type("RECORD"))
    print(f"OK: {stream_count} stream(s), {record_count} record(s), clean exit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
