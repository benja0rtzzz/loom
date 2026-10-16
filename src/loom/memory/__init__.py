"""Memory & state.

SQLite (+ sqlite-vec) store plus a pluggable, per-bundle memory policy (the
`policies/` subpackage). Persists the distilled, non-reconstructable layer only;
raw bulk stays at the source. RAG/semantic recall applies here, not to the audit
log. See DESIGN.md §7.
"""
