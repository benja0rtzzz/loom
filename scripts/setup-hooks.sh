#!/usr/bin/env bash
# One-time per clone: point git at this repo's tracked hooks (.githooks/) so
# pre-commit and commit-msg run for every committer. `core.hooksPath` lives
# in .git/config, which git never tracks — this script is the mechanized
# wiring step that makes a fresh clone pick the hooks up; run it once after
# cloning (see CLAUDE.md's Commands section).
set -euo pipefail
# CDPATH makes `cd` print its target, corrupting $(cd … && pwd) captures
# when the script is invoked via a relative path — neutralize it.
unset CDPATH

repo_root="$(git rev-parse --show-toplevel)"

# Guard: refuse from a linked worktree. core.hooksPath is
# written to the repo-shared .git/config, not anything worktree-scoped — a
# worktree-running agent that executed this rewired hooks for every sibling
# worktree at once (a self-corrected incident). This is one-time-per-
# clone wiring; it only ever needs to run from the main checkout.
_git_dir_raw="$(git rev-parse --git-dir)"
_common_dir_raw="$(git rev-parse --git-common-dir)"
_git_dir_abs="$(cd "$_git_dir_raw" && pwd -P)"
_common_dir_abs="$(cd "$_common_dir_raw" && pwd -P)"
if [ "$_git_dir_abs" != "$_common_dir_abs" ]; then
    echo "setup-hooks: refusing — this is a linked worktree, not the main checkout." >&2
    echo "core.hooksPath lives in the repo-shared .git/config; running this from" >&2
    echo "a worktree would rewire hooks for every sibling worktree at once." >&2
    echo "Run it once from the main checkout instead." >&2
    exit 1
fi

git config core.hooksPath .githooks
chmod +x "$repo_root/.githooks/pre-commit" "$repo_root/.githooks/commit-msg"
echo "git hooks wired: core.hooksPath = .githooks"
