"""`python -m loom.config <bundle.yaml|.json> ...` — print each agent's definition.

Each argument is validated via :func:`~loom.config.loader.load_bundle` before being
described: an invalid bundle must fail loudly at describe time, never render a
partial or misleading outline from an unvalidated dict (ADR 0002 — a bundle's
contract is enforced, not guessed at). An invalid bundle prints its
:class:`~loom.errors.BundleInvalid` message to stderr and the run exits non-zero;
a valid bundle describes from the raw parsed dict (validation gates, not replaces, it).

``--doctor`` swaps the describe step for :func:`~loom.config.preflight.run_preflight`:
still validated first, then every environment probe runs and prints one
consolidated report; a failing probe also exits non-zero.
``--launchd`` swaps it for :func:`~loom.config.launchd.render_core_plist`: the heartbeat
plist with ``StartInterval`` taken from the bundle's timer (``goal.evaluate_every``, or ``schedule.every`` without a goal).
"""

from __future__ import annotations

import sys

from ..errors import BundleInvalid
from .launchd import render_core_plist
from .loader import describe_agent, load_bundle, load_config
from .preflight import run_preflight


def main(argv: list[str] | None = None) -> int:
    """Describe (or, with ``--doctor``, preflight-check; with ``--launchd``, render the
    heartbeat plist for) every bundle in ``argv``
    (default: ``sys.argv[1:]``). Returns the process exit code — non-zero if any
    argument failed validation or, under ``--doctor``, any probe failed; the rest
    of ``argv`` still runs (one bad bundle in a batch must not hide the others)."""
    if argv is None:
        argv = sys.argv[1:]
    doctor = "--doctor" in argv
    launchd = "--launchd" in argv
    if doctor and launchd:
        print("--doctor and --launchd are exclusive; pass one", file=sys.stderr)
        return 2
    paths = [a for a in argv if a not in ("--doctor", "--launchd")]
    exit_code = 0
    for arg in paths:
        try:
            bundle = load_bundle(arg)
        except BundleInvalid as exc:
            print(str(exc), file=sys.stderr)
            exit_code = 1
            continue
        if doctor:
            report = run_preflight(bundle)
            print(report.render())
            if not report.ok:
                exit_code = 1
            continue
        if launchd:
            try:
                print(render_core_plist(bundle, arg), end="")
            except ValueError as exc:
                print(f"{arg}: {exc}", file=sys.stderr)
                exit_code = 1
            continue
        print(describe_agent(load_config(arg)))
        print()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
