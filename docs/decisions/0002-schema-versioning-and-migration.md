# 0002 — Schema versioning & migration policy

**Decision.** Every bundle declares the contract version it targets, and Loom, never the user,
carries an older bundle or store forward.

1. **The version is required.** `schema_version` has no default: an absent marker is a load error, never a guess that reinterprets an old file under a new contract.
2. **Backward compatible by default.** A newer runtime loads an older bundle; an additive change only adds optional fields with defaults.
3. **A breaking change is a new major version with convert-on-load.** Not built yet: the intent is that Loom migrates the old file in memory and never rewrites it silently.
4. **A deprecation window is for a change that cannot migrate mechanically.** Not built yet.
5. **Newer than the runtime is rejected** with "upgrade Loom", never silently misread.
6. **The store carries its own version,** separate from the bundle's. Loom owns both migration paths: the user never hand-writes a migration or a `.sql` script (store mechanics: ADR 0005).

**Verify.** `tests/test_errors.py::test_load_invalid_message_locates`,
`tests/test_loader.py::TestSchemaVersionCheck::test_schema_version_newer_than_v1_fails`,
`tests/test_loader.py::TestSchemaVersionCheck::test_schema_version_unrecognized_fails`,
`tests/test_schema_freeze.py::test_v1_floor_holds`,
`tests/test_storage_migration.py::test_old_store_rebuilt_once`,
`tests/test_storage_migration.py::test_migrated_store_never_altered`.
