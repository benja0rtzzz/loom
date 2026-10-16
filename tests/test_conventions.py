"""Repo-structural conventions mechanized as tests, per CLAUDE.md's
discriminator ("written the same instruction twice? it wants to be a hook, a
test, or a type"). Three so far:

- ADR references resolve: `ADR NNNN` cited anywhere under src/ or taps/ must
  name a real file in docs/decisions/ — otherwise the cite-the-ADR convention
  (CLAUDE.md, "Cite the ADR at the constraint") is silently unsafe: rename or
  delete an ADR and every citation of it goes stale with nothing to notice.
- Core stays domain-neutral: nothing under src/loom/core may import a
  concrete connector (`taps.*`) or test fixture (`tests.*`) package.
- `LedgerOutcome` (ADR 0013 §2) has no bare-string call site
  under src/ — every write goes through the enum, never a re-spelled literal.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_DECISIONS_DIR = _ROOT / "docs" / "decisions"
_ADR_SCAN_DIRS = [_ROOT / "src", _ROOT / "taps"]
_ADR_PATTERN = re.compile(r"ADR\s+(\d{4})")
_ADR_FILENAME = re.compile(r"^(\d{4})-")

_CORE_DIR = _ROOT / "src" / "loom" / "core"
_FORBIDDEN_TOP_LEVEL_IMPORTS = {"taps", "tests"}


def _existing_adr_numbers():
    numbers = set()
    for path in _DECISIONS_DIR.glob("*.md"):
        match = _ADR_FILENAME.match(path.name)
        if match:
            numbers.add(match.group(1))
    return numbers


def test_adr_references_resolve():
    existing = _existing_adr_numbers()
    assert existing, "expected at least one ADR under docs/decisions/"

    broken = {}
    for base in _ADR_SCAN_DIRS:
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            text = path.read_text(errors="ignore")
            missing = {
                m.group(1) for m in _ADR_PATTERN.finditer(text) if m.group(1) not in existing
            }
            if missing:
                broken[str(path.relative_to(_ROOT))] = sorted(missing)

    assert not broken, (
        "dangling `ADR NNNN` reference(s) — no matching docs/decisions/NNNN-*.md: "
        f"{broken}"
    )


def _imported_top_level_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import — stays within loom.core itself
                continue
            if node.module:
                names.add(node.module.split(".")[0])
    return names


def test_core_stays_domain_neutral():
    """`taps.*` (concrete, vendor/domain-specific connectors) and `tests.*`
    (fixtures, literally named after the domains they exemplify — finance,
    fleet, jenkins, ...) are the only places a domain identity could leak into
    an import statement, since domains themselves are YAML config, not Python
    modules. Checked as an import-graph assertion rather than a word list so
    it never needs updating as new domains/bundles are added.

    core/ is a stub today (no domain logic exists to catch) — this guards the
    surface before it grows, which is the cheapest moment to add the guard.
    """
    if not _CORE_DIR.exists():
        return

    violations = {}
    for path in sorted(_CORE_DIR.rglob("*.py")):
        found = _imported_top_level_names(path) & _FORBIDDEN_TOP_LEVEL_IMPORTS
        if found:
            violations[str(path.relative_to(_ROOT))] = sorted(found)

    assert not violations, (
        "src/loom/core must stay domain-neutral (no taps.*/tests.* imports): "
        f"{violations}"
    )


def _call_func_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _bare_ledger_outcome_literals(path: Path) -> list[str]:
    """String constants in `path` passed as an `outcome=` keyword, or
    positionally into an `ExecutionResult(...)` call, anywhere a
    `LedgerOutcome` member belongs instead."""
    tree = ast.parse(path.read_text(), filename=str(path))
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_func_name(node) == "ExecutionResult":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    hits.append(arg.value)
        for kw in node.keywords:
            if (
                kw.arg == "outcome"
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                hits.append(kw.value.value)
    return hits


def test_ledger_outcome_no_bare_string():
    """Every ledger write goes through `LedgerOutcome.<member>`, never a
    re-spelled string — the ADR 0007 §3 violation (a rule stated at
    every call site becomes a type) this test closes. AST-based rather than a
    plain grep so it can't be fooled by an unrelated enum sharing a spelling
    (`ApprovalStatus.rejected`/`.pending` in `contracts/action.py` are class
    attributes, never `ast.Call` nodes, so they're correctly ignored)."""
    violations = {}
    for path in sorted((_ROOT / "src").rglob("*.py")):
        hits = _bare_ledger_outcome_literals(path)
        if hits:
            violations[str(path.relative_to(_ROOT))] = hits

    assert not violations, (
        "bare outcome string literal(s) where `LedgerOutcome.<member>` belongs: "
        f"{violations}"
    )
