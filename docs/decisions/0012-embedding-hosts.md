# 0012 — Embedding hosts: narrow Loom on their platform, never regress the desktop

**Decision.** When Loom runs embedded in a host application on a constrained platform (the first: an
iPhone app on Python 3.14 via BeeWare's Python-Apple-support), every accommodation is keyed to that
platform and leaves the desktop exactly as it was: same install, same behavior, same speed.

1. **Skip by platform marker.** A dependency the platform cannot install, and the core never
   imports, is skipped there with an environment marker (`sys_platform != "ios"`), never dropped or
   weakened everywhere: a lowest-common-denominator change costs the desktop something real, and the
   platform that asked never notices.
2. **Refuse where a capability is missing.** A feature whose dependency the platform lacks is
   refused, at load and wherever it is compiled at runtime, with a reason naming the field. The
   check asks whether the dependency is present, not which platform this is, so a host that ships it
   later gets the feature with no Loom change, and the rule holds for platforms not yet targeted.
3. **Never substitute a different behavior.** A bundle behaves identically on every platform or is
   refused on one with a reason, never silently different: the honored-or-refused rule (ADR 0007 §7)
   applied across platforms. Python's `re` is never CEL's `matches()` engine where RE2 is missing: a
   different dialect, backtracking where RE2 is linear.
4. **Declare what the host supplies.** A host that supplies its own model, adapters or time zone
   says so in the bundle (`provider: host`, `transport: host`, `timezone: host`), and a mismatch
   between the declaration and what the host passes is refused before any work, by `run_cycle` and,
   for the zone, by `approve()`. The CLI entry points have no host, so they refuse every host
   declaration at load: `load_bundle`'s `allow_host` defaults to off, and only a host application
   passes it. A host never overrides a bundle block silently, and a bundle never names host parts by
   import path, which would tie it to the host's code layout. The bundle and the ledger then say
   truthfully which model and adapters did the work.

**Verify.** `tests/test_ios_lockfile.py::test_desktop_resolution_keeps_server`,
`tests/test_ios_lockfile.py::test_ios_resolution_no_compiled`,
`tests/test_ios_optional_imports.py::test_modules_import_without_fastapi`,
`tests/test_matches_refusal.py::test_compile_cel_refuses_matches`,
`tests/test_matches_refusal.py::test_bundle_capability_refuses_matches`,
`tests/test_host_declarations.py::test_singer_refused_no_spawn`,
`tests/test_host_declarations.py::test_load_stats_extra_missing_refused`,
`tests/test_host_declarations.py::test_load_bundle_host_provider_refused`,
`tests/test_host_declarations.py::test_run_cycle_undeclared_refused`,
`tests/test_calendar_periods.py::test_run_cycle_missing_host_zone`,
`tests/test_release_host_zone.py::test_approve_no_host_zone_refused`.
