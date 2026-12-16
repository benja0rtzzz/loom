# 0010 — Notification delivery: core ships protocols, never vendors

**Decision.** A fired notification is persisted, then delivered by the engine to the channels its
rule names, over protocol transports only.

1. **Persist, then deliver.** The notification is stored before delivery, so `cooldown` holds across restarts (ADR 0005). Each channel's outcome is recorded too.
2. **Protocols, not vendors.** Core ships `stdout` and `webhook` only: one POST reaches Slack, Discord, ntfy and more. SMTP, SMS and push would drag clients, TLS and retries into core.
3. **Vendor delivery is a separate sink contract, never core.** Not built yet: it will be an additive transport member, mirroring the adapter seam.
4. **Routing is per rule.** A rule names its channel labels, so a typo fails at load. `severity` is never a routing key.
5. **Channels default to `stdout`,** so a rule can never fire into the void.
6. **The engine fires, not the model.** `when` is CEL the engine evaluates; the model influences it only through validated `out.*` fields, and can neither fire nor suppress a rule. Delivery is not a capability: the gate would auto-approve every cycle.

**Verify.** `tests/test_contracts.py::test_notification_unknown_channel`,
`tests/test_contracts.py::test_notification_default_stdout`,
`tests/test_deliver.py::test_rule_one_of_two_channels`,
`tests/test_core_loop.py::test_run_cycle_delivers_every_channel`,
`tests/test_storage.py::test_query_deliveries_by_notification`,
`tests/test_notify_persistence_e2e.py::test_cooldown_across_two_processes`.
