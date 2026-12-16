# 0008 — Security posture: least privilege over Loom-owned data

**Decision.** Handler access, secrets, erasure and posture follow least privilege over Loom-owned
data.

1. **The handler context is the only door** (ADR 0007 §3). A value a handler needs but the model should not choose is Loom's to supply: the bundle never names a path.
2. **Secrets exist only as vault references.** Every credential-bearing field is a `secret_ref`; an inline secret has no spelling. An inference key resolves through `inference.secret_ref`, else `<PROVIDER>_API_KEY` in the environment. A launched adapter gets its secret in an ephemeral 0600 file, never an env var or argv, since env parsers flatten nested keys. A resolution failure degrades the adapter that needed it, not the cycle. There is no encryption at rest yet: file permissions are the protection until a backend holds the key elsewhere.
3. **Erasure destroys content, never records.** Crypto-shredding per surface is not built: v1 writes no key, and `audit.erasure: surface` is refused at load (ADR 0007 §7).
4. **Posture is bundle-visible:** a security review reads the YAML, never the code.
5. **The philosophy line** is CLAUDE.md's Conventions: least privilege, and Loom is a tenant, not an admin.

**Verify.** `tests/test_handler_import_boundary.py::test_handler_imports_no_storage`,
`tests/test_workspace.py::test_workspace_is_off_unless_declared`,
`tests/test_singer_launcher.py::test_fetch_config_0600_deleted_after`,
`tests/test_singer_launcher.py::test_fetch_degrades_unresolvable_secret`,
`tests/test_executor.py::test_erasure_v1_writes_no_key`,
`tests/test_refusals.py::test_unhonored_spelling_refused`,
`tests/test_api_host.py::test_main_default_refuses_foreign`.
