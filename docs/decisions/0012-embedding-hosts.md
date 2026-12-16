# 0012 — Embedding hosts: narrow Loom on their platform, never regress the desktop

**Decision.** When Loom runs embedded in a host application on a constrained platform, every accommodation is keyed to that
platform and leaves the desktop exactly as it was: same install, same behavior, same speed.

1. **Skip by platform marker** for a dependency the platform cannot install and the core never imports. Never drop or weaken it everywhere: a lowest-common-denominator change costs the desktop something real.
2. **Refuse where a capability is missing,** at load and at runtime compile, with a reason naming the field. The check asks whether the dependency is present, not which platform this is, so a host that ships it later needs no Loom change.
3. **Never substitute a different behavior.** A bundle behaves identically on every platform or is refused on one with a reason (ADR 0007 §7). Python's `re` never stands in for CEL's `matches()` where RE2 is missing.
4. **Declare what the host supplies** (`provider: host`, `transport: host`, `timezone: host`). A mismatch is refused before any work. The CLI has no host, so it refuses host declarations at load: `allow_host` is off unless a host application passes it. A bundle never names host parts by import path, and the ledger says truthfully which model and adapters did the work.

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
