# 0008 — Security posture: least privilege over Loom-owned data

**Decision.** Handler access, secrets, erasure and posture follow least privilege over Loom-owned
data.

1. **The handler context is the only door.** Handler code reaches Loom-owned data only through the
   scoped, audited handler context; importing `loom.storage` or opening the SQLite file from a
   handler root is a test-caught bug (ADR 0007 §3). Its first built part is the workspace: a
   capability declaring `workspace: true` gets a Loom-made folder as its handler's `workspace=`
   keyword. A value a handler needs but the model has no business choosing is Loom's to supply: the
   bundle never names a path (it could point a handler anywhere, and a model echoing one misquotes
   it), the app only reads what the handler wrote, and the model sees none of it. A handler's own
   credential will reuse this delivery, never a second door. A bundle `name` is a plain path
   segment: it names the store file and workspace folder.
2. **Secrets exist only as vault references.** Every credential-bearing field is a `secret_ref`; an
   inline secret has no spelling, and a `secret_ref` field with no reader yet is refused at load.
   Inference keys are not bundle fields: an HTTP provider reads `<PROVIDER>_API_KEY` from the
   environment.
   - The v0 backend is a file under `.loom/secrets/` (0600 files, 0700 directory); `SecretBackend`
     is the seam a keychain backend implements; the default stays Loom's own store.
   - No encryption at rest in v0: an unattended agent has no moment to supply a passphrase, and a
     key stored beside the data protects nothing. File permissions are the protection until a
     backend holds the key elsewhere.
   - A launched adapter gets its secret in a 0600 ephemeral `--config` file, deleted when the
     process exits, never an env var or argv: env-var config parsers flatten nested keys such as an
     OAuth credential's.
   - A resolution failure degrades the adapter that needed it, not the whole cycle.
3. **Archived, never deleted: erasure is crypto-shredding.** No ledger row is ever deleted
   (ADR 0013). Erasure destroys content, not records: payload columns on an erasable surface are
   encrypted per surface, and destroying the surface key erases them while every row, stage and
   `gen_ai.*` statistic survives. Audit needs the record forever; privacy may need the content gone.
   - Granularity is posture, not a knob: per-surface keys, fixed, since a configurable scheme could
     weaken erasure.
   - The bundle author decides where, not how: an opt-in erasure mark per recording surface, beside
     `payloads` and `archive_after` (ADR 0007 §6), and a nullable `erasure_key_id` on ledger rows:
     `IS NOT NULL` is the proof of erasability, and "encrypted" has no spelling without a key. Rows
     written before a surface opts in stay un-shreddable.
   - v1 writes NULL and encrypts nothing; until per-surface keys exist, `audit.erasure: surface` is
     refused at load (ADR 0007 §7). `payloads: lean` and `archive_after` stay independent layers.
4. **Posture is bundle-visible.** A security review reads the YAML, never the code: `payloads: lean`
   on sensitive surfaces; human floors on mutating capabilities (`dangerous` rejects `auto` and
   `parent`); deny-default child policy with restriction-only deltas; `secret_ref`-only credentials;
   `workspace: true`, never a path; tightening-only condition composition; erasure marks per
   surface.
5. **The philosophy line** (DESIGN.md §1 points here): least privilege; Loom is a tenant, not an
   admin; data minimization by surface; nothing un-audited touches Loom-owned state.

**Verify.** `tests/test_handler_import_boundary.py::test_handler_imports_no_storage`,
`tests/test_workspace.py::test_workspace_is_off_unless_declared`,
`tests/test_singer_launcher.py::test_fetch_config_0600_deleted_after`,
`tests/test_singer_launcher.py::test_fetch_degrades_unresolvable_secret`,
`tests/test_executor.py::test_erasure_v1_writes_no_key`,
`tests/test_refusals.py::test_unhonored_spelling_refused`,
`tests/test_api_host.py::test_main_default_refuses_foreign`.
