"""Regression coverage for scripts/setup-hooks.sh's worktree guard:
core.hooksPath lives in the repo-shared .git/config, so running this
one-time wiring script from a linked worktree would silently rewire hooks
for every sibling worktree at once — a real incident, since self-corrected.
Runs the real script as a subprocess against a throwaway repo (+ a real
linked worktree) under `tmp_path` — never against the real Loom repo or its
live worktrees.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO_ROOT / "scripts" / "setup-hooks.sh"


def _git(args, cwd, check=True):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=check
    )


@pytest.fixture
def repo(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(["init", "-q"], main)
    _git(["config", "user.email", "test@example.com"], main)
    _git(["config", "user.name", "Test"], main)
    hooks_dir = main / ".githooks"
    hooks_dir.mkdir()
    (hooks_dir / "pre-commit").write_text("#!/usr/bin/env bash\nexit 0\n")
    (hooks_dir / "commit-msg").write_text("#!/usr/bin/env bash\nexit 0\n")
    (main / "README.md").write_text("hello\n")
    _git(["add", "."], main)
    _git(["commit", "-q", "-m", "init"], main)
    return main


def test_setup_hooks_wires_hookspath(repo):
    result = subprocess.run(
        ["bash", str(_SCRIPT)], cwd=repo, capture_output=True, text=True
    )

    assert result.returncode == 0, result.stderr
    hooks_path = _git(["config", "core.hooksPath"], repo).stdout.strip()
    assert hooks_path == ".githooks"


def test_setup_hooks_refuses_worktree(repo):
    # Breaks-when-broken: if the worktree guard were dropped, this would
    # silently wire core.hooksPath from inside the worktree instead of
    # refusing — mutating the shared .git/config every sibling worktree
    # reads.
    wt = repo.parent / "wt"
    _git(["worktree", "add", "-q", "-b", "feature", str(wt)], repo)

    result = subprocess.run(
        ["bash", str(_SCRIPT)], cwd=wt, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "worktree" in result.stderr
    hooks_path = _git(
        ["config", "core.hooksPath"], repo, check=False
    ).stdout.strip()
    assert hooks_path == ""


def test_setup_hooks_has_no_codex_step(repo, tmp_path):
    """Codex's guard left Loom: a tracked scripts/codex/ is no longer installed into $CODEX_HOME, which
    stays as it was, and no process text says Codex works here."""
    source = repo / "scripts" / "codex"
    source.mkdir(parents=True)
    (source / "loom-guard.sh").write_text("#!/bin/sh\nexit 0\n")
    (source / "hooks.json").write_text('{"hooks": {"PreToolUse": []}}\n')
    (source / "loom.rules").write_text("# rules\n")
    home = tmp_path / "codex-home"
    home.mkdir()
    done = subprocess.run(["bash", str(_SCRIPT)], cwd=repo, capture_output=True, text=True,
                          env={**os.environ, "CODEX_HOME": str(home)})
    assert done.returncode == 0, done.stderr
    assert list(home.iterdir()) == [] and "codex" not in (done.stdout + done.stderr).lower()
    assert not (_REPO_ROOT / "scripts" / "codex").exists()
    for text in ("CLAUDE.md", *(f"docs/protocols/{p.name}" for p in (_REPO_ROOT / "docs" / "protocols").glob("*.md"))):
        assert "codex" not in (_REPO_ROOT / text).read_text(encoding="utf-8").lower(), text


# The names Codex's guard went by, spelled in pieces so this file does not carry them. Loom's Codex inference
# provider is product code (`src/`, `connectors/`, `clients/`) and stays; the guard it once shipped does not.
_GUARD_NAMES = ("loom-" + "guard", "CODEX_" + "HOME", "loom." + "rules", "scripts/" + "codex")
_PRODUCT = ("src/", "connectors/", "clients/")


def test_no_file_names_the_codex_guard():
    """Nothing tracked outside the product names the guard: not a doc, a script, a hook, a setting or a test (this one
    aside, which builds a fixture of it)."""
    tracked = subprocess.run(["git", "ls-files", "-z"], cwd=_REPO_ROOT, capture_output=True, check=True).stdout
    paths = [p for p in tracked.decode().split("\0") if p and not p.startswith(_PRODUCT)]
    assert len(paths) > 100 and "CLAUDE.md" in paths
    hits = []
    for path in paths:
        file = _REPO_ROOT / path
        if path == "tests/test_setup_hooks.py" or not file.is_file():
            continue
        data = file.read_bytes()
        hits += [f"{path}: {name}" for name in _GUARD_NAMES if name.encode() in data]
    assert hits == []

