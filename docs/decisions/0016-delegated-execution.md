# 0016 — Delegated execution: a capability runs in a runtime Loom governs

**Decision.** When a capability is carried out inside an agent runtime Loom did not write, Loom
compiles the bundle into the policy that runtime enforces, and Loom stays the reference for every
decision.

1. **One capability per delegated task.** The bundle declares one capability for the whole task;
   its approval and conditions gate the task. Its inner rules, one per runtime tool, use Loom's
   vocabulary (approval modes and CEL conditions, ADR 0003) and can only tighten. One action per
   task keeps the ledger and the YAML posture readable (ADR 0008 §4).
2. **Policy is compiled; Loom is the reference.** Loom compiles a policy IR stamped with the bundle
   revision and hash. The runtime enforces it in its own process: static rules become runtime
   permissions, conditions run in an in-process engine, and a veto runs before any tool executes.
   A shared conformance corpus holds every engine to Loom's verdicts, and `matches()` uses RE2
   (ADR 0012 §3). 
3. **Authority is leased.** Policy and budgets hold under a lease and a revocation epoch. An
   expired lease or a newer epoch denies, so a runtime can never outlive its authority. Token
   budgets are checked before each model call; a runtime that cannot refuse a model call cannot
   host the capability. A lease read names the run's folder.
4. **Escalation goes through Loom.** A `parent` or `human` verdict becomes a Loom release request,
   never the runtime's own prompt: one approval door. A run learns of releases and lease changes
   over `WS /stream`, never by polling.
5. **Audit splits by meaning.** The ledger records the delegated action and every escalation
   (ADR 0013). Runtime tool calls are observations, written to a local outbox before the tool runs, shipped idempotent by key. Every run ends in one `action` record keyed by its lease. A cancel from the run's own bound ends it and records it; a stop of Loom ends it unrecorded, and the next start resumes it under the same lease and session, once. A lease revoked on purpose records a failure instead.
6. **The sandbox sits at the workspace seam.** Every process the runtime spawns runs under the OS
   sandbox, in a Loom-made workspace (ADR 0008 §1), through the runtime's workspace seam. A remote
   workspace implements the same seam rather than adding a new one.
7. **Children translate, or are refused.** A Loom child becomes the runtime's own sub-agent:
   - Tools, rules, approval, depth and child limits carry over and are enforced at the veto.
   - The adapter handles `ttl`, ephemeral sessions and each child's own goal check.
   - Workers run in the background and wake their parent, both when they go idle and through a
     report tool before they finish.
   - A child never outlives its parent.
   - A field the runtime cannot honor is refused at load (ADR 0007 §7).
8. **Goals are Loom's.** Loom's deterministic objectives replace the runtime's own goal judgment.
9. **Providers are called directly.** The runtime calls model providers as the bundle's
   `inference` block declares, with no proxy in between. A run's model key is the `secret_ref` of that
   block, resolved from Loom's secret store (ADR 0008 §2) and passed to the runtime as `LOOM_MODEL_KEY`,
   never the provider's own variable; without `secret_ref`, from the environment.
10. **Adapt first, patch minimally.**  A patch
    to the runtime must be one its maintainers could accept, and every patch is listed beside the
    adapter.

**Verify.** `tests/test_policy_ir.py::test_ir_stamps_revision_and_hash`,
`tests/test_policy_ir.py::test_compiled_ir_matches_python_verdicts`,
`tests/test_policy_ir.py::test_inner_rules_only_tighten`,
`tests/test_delegated_release.py::test_escalation_parks_a_release`,
`tests/test_delegated_release.py::test_escalation_parks_on_task_schema`,
`tests/test_delegated_release.py::test_approve_escalation_skips_handler`,
`tests/test_delegated_release.py::test_approve_streams_gate_approved`,
`tests/test_delegated_release.py::test_reject_streams_gate_failed`,
`tests/test_api_stream.py::test_lease_revoke_streams_after_connect`,
`tests/test_delegated_release.py::test_store_before_change_seq_is_migrated`,
`tests/test_delegated_run.py::test_secret_ref_gives_model_key`,
`tests/test_delegated_run.py::test_bad_model_key_fails_before_run`,
`tests/test_delegated_audit.py::test_outbox_replay_is_idempotent`,
`tests/test_child_translation.py::test_untranslatable_child_refused`,
`tests/test_child_translation.py::test_spawn_verdict_on_compiled_children`,
`tests/test_policy_ir.py::test_child_loosening_refused_at_load`,
`tests/test_harness_opencode.py::test_writes_compiled_ir_and_passes_run`,
`tests/test_delegated_run.py::test_failure_writes_one_run_record`,
`tests/test_delegated_run.py::test_stopped_run_resumes_its_session`,
`tests/test_delegated_run.py::test_startup_records_a_reply_left`,
`tests/test_delegated_release.py::test_get_lease_names_its_run_dir`.
