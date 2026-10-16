"""Drift guard for `docs/deploy.md`.

The doc is written against landed behavior and is never allowed to restate
what another file owns — which also means it can silently go stale the
moment that other file changes. This is cheap insurance, not doc coverage:
every path the doc names still exists, and the `codex-cli` version floor it
quotes verbatim stays byte-identical to the real constant it's quoting. It
clones the new repository, and no tracked file names the old one.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from loom.inference.codex import MIN_CODEX_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC = REPO_ROOT / "docs" / "deploy.md"

# Every repo-relative path docs/deploy.md points a reader at.
REFERENCED_PATHS = [
    "scripts/setup-hooks.sh",
    "deploy/launchd/README.md",
    "deploy/launchd/com.loom.api.plist",
    "deploy/launchd/com.loom.core.plist",
    "src/loom/inference/codex.py",
    "src/loom/core/__main__.py",
    "src/loom/core/loop.py",
    "src/loom/contracts/bundle.py",
    "tests/bundles/bundle.reference.yaml",
    "tests/bundles/bundle.migration.yaml",
    "tests/test_core_main.py",
    "pyproject.toml",
]


def test_deploy_doc_referenced_paths_exist():
    missing = [rel for rel in REFERENCED_PATHS if not (REPO_ROOT / rel).exists()]
    assert not missing, f"docs/deploy.md references path(s) that no longer exist: {missing}"


def test_deploy_doc_quotes_min_codex():
    version_str = ".".join(map(str, MIN_CODEX_VERSION))
    text = DOC.read_text()
    assert version_str in text, (
        f"docs/deploy.md's quoted codex-cli version floor has drifted from the real "
        f"MIN_CODEX_VERSION ({version_str}) in src/loom/inference/codex.py"
    )


def test_deploy_doc_clones_the_new_repo():
    """The first step clones the repository this tree is the first commit of, and changes into its folder."""
    lines = DOC.read_text(encoding="utf-8").splitlines()
    clone = "git clone https://github.com/benja0rtzzz/loom.git"
    assert clone in lines, "the doc's first step no longer clones the new repository"
    assert lines[lines.index(clone) + 1] == "cd loom"


# The new repository's name and checkout folder; any other spelling of either is the old one's.
_OLD_NAMES = re.compile(rb"benja0rtzzz/loom|documents" + rb"/loom", re.IGNORECASE)
_NEW_NAMES = {b"benja0rtzzz/loom", b"Documents" + b"/loom"}


def _old_names(data: bytes) -> list[bytes]:
    return [found for found in _OLD_NAMES.findall(data) if found not in _NEW_NAMES]


@pytest.mark.parametrize("text, found", [
    (b"benja0rtzzz/" + b"Loom", True), (b"Benja0rtzzz/" + b"Loom", True), (b"BENJA0RTZZZ/" + b"LOOM", True),
    (b"/Users/you/Documents" + b"/Loom", True), (b"/Users/you/documents" + b"/loom", True),
    (b"benja0rtzzz/loom", False), (b"/Users/you/Documents" + b"/loom", False), (b"Documents/other", False),
], ids=["slug, old case", "account capital", "all capitals", "path, old case", "path, lower d", "slug, new",
        "path, new", "another folder"])
def test_the_old_names_are_found(text, found):
    assert bool(_old_names(text)) is found


def test_no_file_names_the_old_repo():
    """Neither the old repository's name nor the old checkout folder, in any spelling but the new one's: GitHub reads
    a path without its case, so a capital in the account or the repository still names the old repository, and only
    the lower-case `benja0rtzzz/loom` is the new. This file spells the old names in parts, so it passes its own scan."""
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True).stdout
    tracked = [REPO_ROOT / p.decode() for p in listed.split(b"\0") if p]
    assert len(tracked) > 100, "the scan found no tree: it would pass vacuously"
    assert [p.relative_to(REPO_ROOT) for p in tracked if p.is_file() and _old_names(p.read_bytes())] == []
