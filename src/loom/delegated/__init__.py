"""Delegated execution: a coding runtime run under Loom's policy (goal #17).

`ir.py` compiles a bundle's coding capability into the policy IR a runtime enforces;
`verdict.py` is the one verdict function both engines (this one and loom-code's) implement,
checked against the shared corpus in `tests/fixtures/delegated/policy_corpus.json`.
`children.py` translates a bundle's children into the IR's child block, refusing what the
runtime cannot honor. `leases.py` and `escalation.py` hold the leases a run works under and
the escalations it parks for release; `outbox.py` replays the runtime's audit outbox as
observations.
"""
