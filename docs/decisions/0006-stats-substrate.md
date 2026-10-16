# 0006 — Stats: the LeJEPA representation-geometry substrate

**Decision.** The `stats` table samples the reasoning model's representation geometry as a research
substrate, not an operational metric: one schema whatever the source, tagged so samples of different
fidelity or condition are never pooled.

1. **Append-only, forward-only, never rolled up** (a retention class of ADR 0005). With no backfill,
   a sample with a missing or wrong tag cannot be fixed later; it must be discarded.
2. **Two fidelities, one table.** `proxy` embeds the agent's validated output text
   (`recommendation`, `rationale` and declared `out.*`) with a fixed, local, pinned
   sentence-transformers model (float32 out): reproducible, with no cloud-API drift. `faithful` is
   the reasoning model's own hidden state captured in process (for example an MLX final-layer
   residual stream), with no server round-trip and no fork. A faithful writer is additive, never a
   migration.
3. **The two piles are never pooled.** The proxy's chain is hidden state, then English, then an
   embedder, so a collapse it shows may be the embedder's geometry, or text squeezing out internal
   variation: it answers "does goal-conditioning narrow what the agent says". Only faithful answers
   "does it collapse how the agent represents". The `fidelity` tag keeps analysis from merging them.
4. **Raw float32, never quantized.** The vector is the measurement instrument; int8, binary or
   Matryoshka quantization injects noise into the geometry under study. Quantize a downstream copy
   if storage demands it, never the logged sample.
5. **Whiten before measuring.** Transformer embeddings are anisotropic, so isotropy, Gaussianity or
   R² on a raw cloud confounds the goal effect with the space's own; whitening (ZCA) is a required
   analysis step, not an optional cleanup.
6. **The condition is two independent columns:** `goal_present` (the manipulation, set before the
   cycle) and `objective_status` (`pass`, `fail` or `no_data`, the measured outcome). One slot for
   both would cost the goal-off arm its outcome label and confound "the goal was absent" with "more
   failing cycles", and `no_data` is a first-class result (ADR 0004). Running moments are kept per
   `(fidelity, goal_present, objective_status)`.

**Verify.** `tests/test_storage.py::test_stats_vector_float32_not_quantized`,
`tests/test_storage.py::test_stats_independent_axes`,
`tests/test_storage.py::test_stats_moments_scoped_per_group`,
`tests/test_inference.py::test_embedder_casts_to_float32`,
`tests/test_core_loop_stats.py::test_stats_off_writes_nothing`. Gating and read surface:
DESIGN.md §12.
