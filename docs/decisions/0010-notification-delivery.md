# 0010 — Notification delivery: core ships protocols, never vendors

**Decision.** A fired notification is persisted, then delivered by the engine to the channels its
rule names, over protocol transports only.

1. **Persist, then deliver.** The notification is stored before delivery, so `cooldown` holds across
   restarts and every consumer can see what fired (ADR 0005); each channel's delivery outcome is
   recorded durably too.
2. **Core ships exactly two transports, `stdout` and `webhook`, and no vendor sink.** Protocol, not
   vendor, is the line: like the OpenAI-compatible inference transport, `webhook` speaks a protocol,
   and one POST reaches Slack, Discord, ntfy, WhatsApp's Graph API or a personal endpoint. SMTP, SMS
   and push drag a client, TLS, retries and bounce handling into core.
3. **Vendor delivery is a separate sink contract, never core:** a Singer-target-shaped sink process, the
   mirror of the adapter seam, with its own wire protocol, process lifecycle and delivery semantics.
   It arrives as one additive transport member, not a rework.
4. **Routing is per rule.** A rule lists the channel labels it goes to, so a typo fails at load.
   `severity` stays semantic and is never a routing key: routing by it would force an `info` rule
   wanted on a phone to be relabelled `critical`.
5. **Channels default to a single `stdout` channel,** so a rule can never fire into the void.
6. **The trigger is deterministic and engine-fired.** `when` is CEL the engine evaluates; the model
   influences it only through validated `out.*` fields and can neither fire nor suppress a rule.
   Delivery is not a capability: the capability pipeline gates what the model proposes, and here it
   would auto-approve every cycle, with inert `risk`, `approval` and `condition` on every sink.

**Verify.** `tests/test_contracts.py::test_notification_unknown_channel`,
`tests/test_contracts.py::test_notification_default_stdout`,
`tests/test_deliver.py::test_rule_one_of_two_channels`,
`tests/test_core_loop.py::test_run_cycle_delivers_every_channel`,
`tests/test_storage.py::test_query_deliveries_by_notification`,
`tests/test_notify_persistence_e2e.py::test_cooldown_across_two_processes`.
