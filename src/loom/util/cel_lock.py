"""Process-wide lock serializing CEL *compilation* only (ADR 0003 §8).

`celpy.celparser.CELParser.CEL_PARSER` (the Lark grammar) is a **class-level**
singleton shared by every `celpy.Environment` — including distinct
`Environment` instances in distinct modules, and `contracts/cel.py::compile_cel`'s
fresh-`Environment`-per-call. A per-module lock is therefore not enough: two
different modules' `.compile()` calls race on that one shared object just as
readily as two calls on the same `Environment`. Every runtime compile site
(`storage/rollup.py`, `safety/evaluator.py`, `safety/gate.py`,
`safety/notify.py`, `safety/pushdown.py`, `storage/margin.py`, and their calls into
`contracts/cel.py::measure_refs`, which also compiles) takes *this* one lock
around `.compile()` only — `.program()`/`.evaluate()` run an already-parsed
AST and touch no shared parser state, so they stay outside the lock and fully
parallel (ADR 0003 Watch: don't serialize the hot path).
"""

from __future__ import annotations

import threading

CEL_COMPILE_LOCK = threading.Lock()
