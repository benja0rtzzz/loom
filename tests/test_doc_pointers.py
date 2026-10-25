"""Pointer-liveness: docs must point at truth that still exists.

CLAUDE.md's "no second sources of truth": docs point at where truth lives; a
stale pointer looks authoritative and isn't. Walks CLAUDE.md, DESIGN.md, and
docs/decisions/*.md, asserting two pointer shapes resolve:
  (a) backtick-quoted repo paths under src/, tests/, scripts/, docs/,
      .githooks/, or .claude/; a pytest node id (`tests/x.py::test_y`) must
      also name a test its file defines
  (b) "DESIGN.md §N" refs, checked against DESIGN.md's own `## N.` headings
Every numbered ADR's Verify line names at least one test by node id.
Extraction is deliberately conservative: a missed pointer is acceptable, a
false-positive failure on ordinary prose is not.
"""
from __future__ import annotations

import ast
import functools
import re
from glob import glob
from pathlib import Path

import pytest

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DESIGN_MD = _REPO_ROOT / "DESIGN.md"

_DOC_SOURCES = [
    _REPO_ROOT / "CLAUDE.md",
    _DESIGN_MD,
    *sorted((_REPO_ROOT / "docs" / "decisions").glob("*.md")),
]

# Conservative on purpose: only paths backtick-quoted in full, starting with
# one of these top-level directories, with no whitespace inside the token
# (a real repo path never contains a space; prose that happens to start with
# one of these words but continues as a sentence will contain one).
_PATH_PREFIX = r"(?:src|tests|scripts|docs|\.githooks|\.claude)/"
_BACKTICK_PATH = re.compile(r"`(" + _PATH_PREFIX + r"[^`\s]+)`")

_SECTION_REF = re.compile(r"DESIGN\.md\s+§(\d+)")
_DESIGN_HEADING = re.compile(r"^## (\d+)\.", re.MULTILINE)

_TRAILING_PUNCT = ").,;:"


def _extract_paths(text):
    return [m.group(1).rstrip(_TRAILING_PUNCT) for m in _BACKTICK_PATH.finditer(text)]


def _extract_section_refs(text):
    return {int(n) for n in _SECTION_REF.findall(text)}


def _design_headings():
    text = _DESIGN_MD.read_text(encoding="utf-8")
    return {int(n) for n in _DESIGN_HEADING.findall(text)}


@functools.cache
def _body(path):
    """The top level of a Python file, read once: the decision records name tests of the same few files again and again."""
    return ast.parse(path.read_text(encoding="utf-8")).body


def _node_exists(root, node_id):
    """`tests/x.py::Class::test_y` names a file that defines each name in turn."""
    file_part, *names = node_id.split("::")
    path = root / file_part
    if not (path.suffix == ".py" and path.is_file()):
        return False
    scope = _body(path)
    for name in names:
        found = [
            node
            for node in scope
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == name
        ]
        if not found:
            return False
        scope = getattr(found[0], "body", [])
    return True


def _path_exists(rel_path):
    if "::" in rel_path:
        return _node_exists(_REPO_ROOT, rel_path)
    if any(ch in rel_path for ch in "*?["):
        return len(glob(str(_REPO_ROOT / rel_path))) > 0
    return (_REPO_ROOT / rel_path).exists()


@pytest.mark.parametrize("source", _DOC_SOURCES, ids=lambda p: p.name)
def test_backtick_paths_point_at_real_files(source):
    text = source.read_text(encoding="utf-8")
    paths = _extract_paths(text)
    missing = [p for p in paths if not _path_exists(p)]
    assert not missing, "{0} references missing path(s): {1}".format(
        source.name, missing
    )


@pytest.mark.parametrize("source", _DOC_SOURCES, ids=lambda p: p.name)
def test_design_section_references_resolve(source):
    text = source.read_text(encoding="utf-8")
    refs = _extract_section_refs(text)
    headings = _design_headings()
    missing = sorted(refs - headings)
    assert not missing, (
        "{0} references DESIGN.md §{1}, but DESIGN.md has no such "
        "`## N.` heading".format(source.name, missing)
    )


def test_extraction_finds_each_shape():
    """Guards against the extraction regexes silently matching nothing (a
    passing-by-vacuity failure mode) — both pointer shapes are known to be
    in current use across these docs."""
    all_paths = []
    all_refs = set()
    for source in _DOC_SOURCES:
        text = source.read_text(encoding="utf-8")
        all_paths.extend(_extract_paths(text))
        all_refs |= _extract_section_refs(text)
    assert all_paths, "expected at least one backtick-quoted repo path across docs"
    assert all_refs, "expected at least one DESIGN.md §N reference across docs"


_NUMBERED_ADRS = sorted((_REPO_ROOT / "docs" / "decisions").glob("[0-9][0-9][0-9][0-9]-*.md"))
_VERIFY = re.compile(r"^\*\*Verify\.\*\*(.*?)(?:\n\n|\Z)", re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("adr", _NUMBERED_ADRS, ids=lambda p: p.name[:4])
def test_every_adr_verify_names_a_test(adr):
    """An ADR's Verify line names the tests that enforce it (docs/decisions/README.md)."""
    text = adr.read_text(encoding="utf-8")
    match = _VERIFY.search(text)
    assert match, "{0} has no **Verify.** line".format(adr.name)
    assert not text[match.end() :].strip(), "{0}: the Verify line must close the ADR".format(
        adr.name
    )
    node_ids = [p for p in _extract_paths(match.group(1)) if "::" in p]
    assert node_ids, "{0}'s Verify line names no test by node id".format(adr.name)


def test_node_id_resolution_bites(tmp_path):
    (tmp_path / "test_x.py").write_text(
        "def test_a():\n    pass\n\n\nclass TestB:\n    def test_c(self):\n        pass\n"
    )

    assert _node_exists(tmp_path, "test_x.py::test_a")
    assert _node_exists(tmp_path, "test_x.py::TestB::test_c")
    assert not _node_exists(tmp_path, "test_x.py::test_missing")
    assert not _node_exists(tmp_path, "test_x.py::TestB::test_a")
    assert not _node_exists(tmp_path, "test_y.py::test_a")
