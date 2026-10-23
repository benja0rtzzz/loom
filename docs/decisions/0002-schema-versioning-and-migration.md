# 0002 — Schema versioning & migration policy

**Decision.** Every bundle declares the contract version it targets, and Loom, never the user,
carries an older bundle or store forward.

1. **The version is required.** `schema_version` has no default (`apiVersion`-style, the Kubernetes,
   OpenAPI and Helm model). An absent marker is a load error, never an implicit latest or earliest:
   once breaking changes and convert-on-load exist, a guess silently reinterprets an old file under
   a new contract, the one outcome this policy forbids.
2. **Backward compatible by default.** A newer runtime always loads an older bundle; an additive
   change only adds optional fields with defaults.
3. **A breaking change is a new major version plus convert-on-load.** Loom ships the converter and
   migrates the old bundle in memory on load. The file is never rewritten silently, only by an
   explicit `loom bundle upgrade`, so hand-edited files stay stable. This is the Kubernetes CRD
   model (one storage version, several served versions, convert on read) with Confluent's
   backward-by-default compatibility.
4. **A deprecation window is the exception.** Only a change that cannot be migrated mechanically
   (genuine semantic ambiguity) gets one: warn loudly at load, keep accepting for a stated window,
   then reject.
5. **Newer than the runtime is rejected** with "upgrade Loom", never silently misread.
6. **The store carries its own version and migrations,** an axis separate from the bundle's: "my
   config format changed" is not "Loom's tables changed". Loom owns both migration paths, and the
   user never hand-writes a migration or a `.sql` script; the framework absorbs the upgrade burden
   instead of handing users a rewrite deadline (store mechanics: ADR 0005).

**Verify.** `tests/test_errors.py::test_load_invalid_message_locates`,
`tests/test_loader.py::TestSchemaVersionCheck::test_schema_version_newer_than_v1_fails`,
`tests/test_loader.py::TestSchemaVersionCheck::test_schema_version_unrecognized_fails`,
`tests/test_schema_freeze.py::test_v1_floor_holds`,
`tests/test_storage_migration.py::test_old_store_rebuilt_once`,
`tests/test_storage_migration.py::test_migrated_store_never_altered`.
