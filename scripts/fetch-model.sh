#!/usr/bin/env bash
# fetch-model.sh — download a pinned MLX model into a local model directory.
# Maintainer tooling, never Loom's runtime: "declare + probe, never install"
# (maintainer 2026-07-26) — this script probes for its own dependency and
# prints exact remediation rather than installing anything for you.
# Usage: scripts/fetch-model.sh [<hf-repo-id>]   (default: the demo's pin)
set -euo pipefail

# Default is the demo's pin: dense `Qwen3ForCausalLM`, which mlx-lm loads
# directly. Qwen3.5/3.6 are `Qwen3_5ForConditionalGeneration` — mlx-vlm's, not
# mlx-lm's, so the transport cannot load them.
MODEL="mlx-community/Qwen3-4B-4bit"
MODELS_DIR="$HOME/models"
DEST="$MODELS_DIR/$(basename "$MODEL")"

die() { echo "fetch-model: $1" >&2; exit 1; }

# --- Probe: the CLI ---------------------------------------------------------
# `hf` is the current name; `huggingface-cli` is the pre-0.34 spelling. Accept
# either, prefer the new one.
if command -v hf >/dev/null 2>&1; then
    HF=hf
elif command -v huggingface-cli >/dev/null 2>&1; then
    HF=huggingface-cli
else
    die "the Hugging Face CLI is not installed.
  remediation: uv tool install 'huggingface_hub[cli,hf_transfer]'
  then re-run this script."
fi

# --- Probe: accelerated transport -------------------------------------------
# hf_transfer is the real speedup (parallel chunked download). Absence is a
# warning, never a failure — the download works without it, just slower.
if "$HF" env 2>/dev/null | grep -qi 'hf_transfer.*: *1\|HF_HUB_ENABLE_HF_TRANSFER' ||
   python3 -c 'import hf_transfer' >/dev/null 2>&1; then
    export HF_HUB_ENABLE_HF_TRANSFER=1
    echo "fetch-model: hf_transfer enabled (accelerated download)."
else
    echo "fetch-model: hf_transfer absent — download will be slower."
    echo "  remediation (optional): uv tool install 'huggingface_hub[cli,hf_transfer]'"
fi

# --- Probe: authentication ---------------------------------------------------
# Public models download anonymously, but authenticated pulls avoid anonymous
# rate limiting and are the difference the maintainer asked for. Login is
# interactive by design, so this only ever reports and instructs.
if [ -n "${HF_TOKEN:-}" ]; then
    echo "fetch-model: authenticating from \$HF_TOKEN."
elif "$HF" auth whoami >/dev/null 2>&1; then
    echo "fetch-model: authenticated as $("$HF" auth whoami 2>/dev/null | head -1)."
else
    echo "fetch-model: NOT authenticated — anonymous downloads are rate-limited."
    echo "  to authenticate (interactive, run it yourself):  $HF auth login"
    echo "  or non-interactively:  export HF_TOKEN=hf_xxx"
    echo "  continuing anonymously in 5s (Ctrl-C to stop and authenticate first)…"
    sleep 5
fi

# --- Download ----------------------------------------------------------------
# `--local-dir` gives a self-contained directory rather than a cache symlink
# farm, so the bundle's `model:` can point straight at it and the tree can be
# moved or deleted as one unit. Re-runs resume; already-complete files are
# skipped, so this is idempotent.
mkdir -p "$MODELS_DIR"
echo "fetch-model: downloading '$MODEL' -> $DEST"
"$HF" download "$MODEL" --local-dir "$DEST"

# --- Verify ------------------------------------------------------------------
# A partial download that looks like a directory is the failure mode worth
# catching here; mlx-lm's own load is the real proof and belongs to the
# real-inference tier, not to a fetch script.
missing=""
[ -f "$DEST/config.json" ] || missing="$missing config.json"
ls "$DEST"/*.safetensors >/dev/null 2>&1 || missing="$missing *.safetensors"
[ -f "$DEST/tokenizer.json" ] || [ -f "$DEST/tokenizer_config.json" ] ||
    missing="$missing tokenizer"
[ -z "$missing" ] || die "download looks incomplete — missing:$missing
  re-run this script; it resumes rather than restarting."

echo
echo "fetch-model: done — $(du -sh "$DEST" | cut -f1) at $DEST"
echo
echo "Point the bundle at it (the mlx transport expands '~'):"
echo "  inference:"
echo "    provider: mlx"
echo "    model: \"${DEST/#$HOME/~}\""
