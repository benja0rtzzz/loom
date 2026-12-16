# 0003 — Policy conditions: a standard expression language, never a homegrown DSL

**Decision.** A conditional rule that gates an action is a CEL expression, the sandboxed,
non-Turing-complete language Kubernetes and Cloud IAM use for conditions, never a rule language of
our own.

1. **Hard rules live in code, not prompt prose.** A condition layers on the capability's `approval` floor and `params_schema` bounds; a homegrown language becomes a buggy half-language.
2. **Domain meaning comes from bindings, not the core grammar.** A capability condition evaluates over `{m, actor, action}`; `m.*` is the measures namespace (ADR 0004).
3. **`actor` is engine-supplied, never model-sourced.** It is the `Principal` bound from the cycle's real trigger: the authenticated API caller, or Loom's own principal for a cycle it starts. Never gate on `action.params.<identity>`: the model reports that field, so the model it constrains can spoof it. Every `actor.*` reference must resolve to a declared `Principal` field at load.
4. **Absent signal cannot auto-approve.** The gate resolves an ordered mode, `auto < parent < human < deny`, from the floor and the condition. A `NO_DATA` measure raises the mode to at least `human`, never below the floor: a routed outcome, not an error. Denying outright would brick every cold-start bundle.
5. **A broken condition halts the cycle.** Malformed CEL, a dangling `m.*` or `actor.*` reference, or a non-boolean result raises `GateEvaluationError`: the condition is Loom's own config, so the cycle fails closed. A reference to `now` is refused at load; the runtime raise is only a backstop. It never shares the swallowing path: one malformed row must not wedge a scan.
6. **Only `auto` executes** (ADR 0007 §2).
7. **A parked proposal never expires by age.** Release re-validates and re-runs the gate, and fails if the condition no longer holds.
8. **CEL compilation is serialized, evaluation is not.** celpy's parser is a shared singleton, and a lock, not a cache, avoids unbounded memory from caller text.
9. **`now` is not bound** (see §5).
10. **The celpy fork pin** follows its `pyproject.toml` comment.

**Verify.** `tests/test_policy_gate.py::test_no_data_raises_to_human_floor`,
`tests/test_policy_gate.py::test_malformed_cel_names_cap_condition`,
`tests/test_policy_gate.py::test_now_is_not_bound_and_raises`,
`tests/test_contracts.py::test_capability_actor_ref_resolves`,
`tests/test_executor.py::test_parent_pends_handler_not_run`,
`tests/test_safety_release.py::test_approve_condition_fails_now`,
`tests/test_safety_release.py::test_approve_fails_when_revalidate_fails`,
`tests/test_cel_compile_lock.py::test_compile_sites_share_one_lock`,
`tests/test_measures.py::test_fleet_bundle_cold_start`.
