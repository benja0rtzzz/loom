"""`python -m loom.export <bundle.yaml|.json> <projection> [--out FILE]` — run one
declared export projection (ADR 0009) over the bundle's audit ledger, emitting
stamped JSONL to `--out` (default: stdout). Read-only against the same SQLite
file `python -m loom.core`/`python -m loom.api` use — see `engine.py`'s path
resolution. Not a scheduler: one export, then exit.
"""

from __future__ import annotations

import argparse
import sys

from ..config import load_bundle
from ..errors import LoomError
from .engine import export_projection, write_jsonl


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="python -m loom.export")
    parser.add_argument("bundle_path")
    parser.add_argument("projection")
    parser.add_argument("--out", default=None, help="output file (default: stdout)")
    args = parser.parse_args(argv)

    bundle = load_bundle(args.bundle_path)
    try:
        rows = export_projection(bundle, args.projection)
        if args.out:
            with open(args.out, "w") as f:
                count = write_jsonl(rows, f)
        else:
            count = write_jsonl(rows, sys.stdout)
    except LoomError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # Never on stdout: with no `--out`, stdout already carries the JSONL itself.
    print(f"loom export {args.projection}: {count} row(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
