# 0003 — CEL for policy conditions (no homegrown rule DSL)

**Decision.** A conditional rule that gates an action is a CEL expression, the sandboxed,
non-Turing-complete language Kubernetes and Cloud IAM use for conditions, never a rule language of
our own.

1. **A condition layers on hard primitives.** Under it sit the capability's `approval` floor and its
   `params_schema` bounds; `risk` is load-time only (`dangerous` bars `auto` and `parent`). The gate
   denies when the condition is false. Hard rules belong in deterministic code, not prompt prose,
   and a homegrown language becomes a buggy half-language.
2. **One general grammar; domain meaning comes from bindings.** The core ships the evaluator and a
   neutral activation context; bundles bring their vocabulary through adapter envelopes and
   `params_schema`. A capability condition evaluates over `{m, actor, action, state}`: `m.*` is the
   measures namespace (ADR 0004; there is no `goal` or `metrics` namespace), `action` is the model's
   `ActionProposal` (`method`, `params`, `rationale`), and `state` is current observations and
   context.
3. **`actor` is engine-supplied, never model-sourced.** It is the `Principal` bound from the cycle's
   real trigger: the authenticated API caller, `system` for a heartbeat, `adapter` for an
   adapter-triggered cycle. It exists only in capability conditions, not in objectives or
   notifications. Gating on `action.params.<identity>` is an anti-pattern: the model reports that
   field, so a condition on it is spoofed by the very model it constrains. Every `actor.*` reference
   must resolve to a declared `Principal` field at load, as every `m.*` must (ADR 0004).
4. **The gate resolves an ordered mode,** `auto < parent < human < deny` (`parent` is a supervising
   agent's sign-off), from the floor and the condition. A measure the condition reads being
   `NO_DATA` raises the mode to at least `human`, never below the floor (`deny` stays `deny`): a
   routed outcome, not an error. Absent signal can neither auto-approve nor loosen a floor, and
   denying outright would brick every cold-start bundle.
5. **A broken condition halts the cycle.** Malformed CEL, a dangling `m.*` or `actor.*` reference, a
   non-boolean result, or a reference to `now` raises `GateEvaluationError`: the condition is Loom's
   own config, so the cycle fails closed and the error surfaces. It mirrors
   `ObjectiveEvaluationError` and never shares the swallowing path: one malformed row must not wedge
   a scan, but one malformed config must halt the cycle.
6. **Only `auto` executes.** The executor acts on literal `auto` alone; every other mode, including
   any added later, takes the pending path: a `parent`-gated proposal pends, never auto-executes
   and never silently widens.
7. A parked proposal never expires by age; releasing it recomputes measures and re-runs validation and the gate, failing if the condition no longer holds.
8. **CEL compilation is serialized, evaluation is not.** celpy's parser is a class-level singleton
   every `Environment` shares, so one process-wide lock wraps every runtime `.compile()`;
   `.program()` and `.evaluate()` stay unlocked and parallel. A lock, not a compile cache: the API's
   `filter` is unbounded caller text, so a cache keyed by expression would be a memory-exhaustion
   vector.
9. **`now` parses but is not bound** in objectives or capability conditions: binding it changes what
   they can express.
10. **The celpy fork pin** follows the tag, retag and exit rules in its `pyproject.toml` comment.

**Verify.** `tests/test_policy_gate.py::test_no_data_raises_to_human_floor`,
`tests/test_policy_gate.py::test_malformed_cel_names_cap_condition`,
`tests/test_policy_gate.py::test_now_is_not_bound_and_raises`,
`tests/test_contracts.py::test_capability_actor_ref_resolves`,
`tests/test_executor.py::test_parent_pends_handler_not_run`,
`tests/test_safety_release.py::test_approve_condition_fails_now`,
`tests/test_safety_release.py::test_approve_fails_when_revalidate_fails`,
`tests/test_cel_compile_lock.py::test_compile_sites_share_one_lock`,
`tests/test_measures.py::test_fleet_bundle_cold_start`.
