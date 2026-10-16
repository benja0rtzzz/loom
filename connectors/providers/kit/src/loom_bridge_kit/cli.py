"""``loom-bridge-kit`` console script: run the conformance kit against a
live endpoint from the shell, no test file required — the quickstart path
(README.md). ``pytest`` remains the real mechanism (kit/README.md); this
is a thin convenience wrapper around ``assert_bridge_conforms``.

Usage: ``loom-bridge-kit -- <base-url> <model>``, e.g.
``loom-bridge-kit -- http://127.0.0.1:8000 bridge-example``.
"""

from __future__ import annotations

import sys

from . import assert_bridge_conforms


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--":
        args = args[1:]
    if len(args) != 2:
        print("usage: loom-bridge-kit -- <base-url> <model>", file=sys.stderr)
        return 2

    base_url, model = args
    try:
        assert_bridge_conforms(base_url, model)
    except AssertionError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"OK: {base_url} ({model}) -- all conformance checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
