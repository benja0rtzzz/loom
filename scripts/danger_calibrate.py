#!/usr/bin/env python3
"""Check the frozen harm calibration and reproduce its report from the code-index database.

The reviewed numeric weights never refit. --check verifies that retained per-commit rows
reproduce the stored counts; neither check nor report reads git or GitHub. --report gives
the implication rates for held-only (touched only paths that hold as how we work) and contracts-touched commits.
Missing observations stay missing, never become a zero. The database retains the calibration cohort independently of
today's repository history.
Run with uv run --offline --no-project --python '>=3.11' python scripts/danger_calibrate.py .
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import danger


# The `danger_calibration` columns read, named so a table missing one refuses like a missing table; the
# code index writes them (tests/test_danger_calibrate.py pins this list).
COLUMNS = ("sha", *danger.FEATURES, "code", "hit", "mutation_known", "held_only", "contracts_touched")


# One row is one non-root commit in the frozen cohort; this table is preserved on index refresh.
def read_rows(db: Path | None = None) -> list[dict]:
    try:
        with danger.index_db(db) as conn:
            rows = [dict(row) for row in conn.execute(f"SELECT {', '.join(COLUMNS)} FROM danger_calibration ORDER BY sha")]
    except RuntimeError as exc:
        hint = "; refresh the index (`loom-code-index refresh`), which migrates the table" if "no such column" in str(exc) else ""
        raise RuntimeError(f"{exc}{hint}") from exc
    if not rows:
        raise ValueError("the database has no retained calibration rows")
    for row in rows:
        for name in (*danger.FEATURES, "code", "hit", "mutation_known"):
            if type(row.get(name)) is not int or row[name] not in (0, 1):
                raise ValueError(f"calibration row {row.get('sha')}: invalid {name}")
        for name in ("held_only", "contracts_touched"):
            if row.get(name) is not None and (type(row[name]) is not int or row[name] not in (0, 1)):
                raise ValueError(f"calibration row {row['sha']}: invalid {name}")
    return rows


def counts_of(rows: list[dict]) -> dict:
    cells: dict[str, list[int]] = {}
    quiet = [0, 0]
    for row in rows:
        key = "".join(str(row[name]) for name in danger.FEATURES)
        pair = cells.setdefault(key, [0, 0]) if row["code"] else quiet
        pair[0] += 1
        pair[1] += row["hit"]
    return {"commits": len(rows), "implicated": sum(r["hit"] for r in rows),
            "cells": dict(sorted(cells.items())), "noncode": quiet}


def check_fit(fit: dict, rows: list[dict]) -> list[str]:
    """Compare the stored sufficient statistics to the retained observations, without deriving weights."""
    return [f"{name}: stored {fit.get(name)!r}, database rows give {value!r}"
            for name, value in counts_of(rows).items() if fit.get(name) != value]


def report(rows: list[dict], fit: dict) -> str:
    counts = counts_of(rows)
    out = [f"Frozen calibration: {counts['commits']} commits, {counts['implicated']} implicated by later fixes (SZZ)",
           "Held-only: the commit touched only paths that hold as how we work; rows recorded before schema 5 were computed "
           "from the retired path list, which differs from danger.CLASSES"]
    for name, label in (("held_only", "Held-only"), ("contracts_touched", "Contracts-touched")):
        observed = [r for r in rows if r[name] == 1]
        n, hit = len(observed), sum(r["hit"] for r in observed)
        rate = f"{hit / n:.1%}" if n else "unavailable"
        out.append(f"{label} implicated: {hit}/{n} ({rate}; missing observations excluded)")
    out.append(f"Frozen fitted harm AUC: {fit['auc']:.4f}; weights and line are unchanged.")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="danger_calibrate.py", description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", nargs="?", const="", metavar="FILE", help="verify frozen counts from retained DB rows")
    mode.add_argument("--report", action="store_true", help="reproduce the calibration headline numbers from DB rows")
    parser.add_argument("--fit", type=Path, default=None, help="reviewed fit file (default: scripts/danger-fit.json)")
    parser.add_argument("--db", type=Path, default=None, help="code-index database (default: LOOM_CODE_INDEX_DB or index default)")
    parser.add_argument("--repo", type=Path, help="accepted for govrun.py compatibility; no git history is read")
    args = parser.parse_args(argv)
    path = Path(args.check) if args.check else args.fit or danger.default_fit_path()
    try:
        fit = danger.load_fit(path)
        rows = read_rows(args.db)
        problems = check_fit(fit, rows)
        if problems:
            print("\n".join(f"{path}: {p}" for p in problems))
            return 1
        print(f"{path}: matches its counts and the retained database rows" if args.check is not None else report(rows, fit))
    except (danger.FitError, OSError, ValueError, RuntimeError) as exc:
        print(f"danger_calibrate: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
