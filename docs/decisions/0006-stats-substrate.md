# 0006 — Stats: a representation-geometry research substrate

**Decision.** The `stats` table samples the reasoning model's representation geometry as a research
substrate, not an operational metric: one schema whatever the source, tagged so samples of different
fidelity or condition are never pooled.

1. **Append-only, forward-only, never rolled up** (ADR 0005). With no backfill, a mis-tagged sample cannot be fixed, so it is discarded.
2. **`proxy` embeds the validated output text** with a fixed, pinned local model, float32. `faithful`, the model's own hidden state, is not built yet; a faithful writer will be additive, never a migration.
3. **The two piles are never pooled.** A proxy collapse may be the embedder's geometry, or text squeezing out internal variation. Only faithful answers whether the agent's representation collapses. The `fidelity` tag keeps them apart.
4. **Raw float32, never quantized.** The vector is the measurement instrument; quantize a downstream copy, never the logged sample.
5. **Whiten before measuring.** Transformer embeddings are anisotropic, so ZCA whitening is a required analysis step.
6. **The condition is two independent columns:** `goal_present` (the manipulation) and `objective_status` (the outcome, where `no_data` is a first-class result, ADR 0004). One slot would confound "goal absent" with "more failing cycles".

**Verify.** `tests/test_storage.py::test_stats_vector_float32_not_quantized`,
`tests/test_storage.py::test_stats_independent_axes`,
`tests/test_storage.py::test_stats_moments_scoped_per_group`,
`tests/test_inference.py::test_embedder_casts_to_float32`,
`tests/test_core_loop_stats.py::test_stats_off_writes_nothing`. Gating and read surface:
DESIGN.md §12.
