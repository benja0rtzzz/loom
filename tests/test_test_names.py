"""Test-name gate: a test name is at most 40 characters, `test_` included.

A name that cannot say its thing in 40 characters names too much: the name gives
the subject under test, the assertions carry the behavior. The limit lives
in `kinds.toml` (kind `test`, ADR 0014), which pre-commit enforces on staged files
too; this parses every .py under tests/ and connectors/**/tests with `ast` (nothing
is imported) and fails, listing offenders, when a test name is too long or when any
def, async def or class name is bound twice in one module or class scope: the later
binding silently shadows the earlier, so its tests never run. pytest collects any
name with the `test` prefix, so this does too.
"""
from __future__ import annotations

import ast
import sys
from functools import cache
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import kinds  # noqa: E402

MAX_NAME = kinds.load_manifest(kinds.default_manifest_path()).kind("test").test_name_max


def check(source, label="<source>"):
    """Return (too_long, repeated, count): offender lines for one module's source."""
    tree = ast.parse(source)
    bound = sorted(kinds.bindings(tree), key=lambda b: b[1].lineno)
    tests = [node for _, node in bound if not isinstance(node, ast.ClassDef) and node.name.startswith("test")]
    too_long = [f"{label}:{n.lineno} {n.name} ({len(n.name)} characters)" for n in kinds.long_test_names(tree, MAX_NAME)]
    times = {}
    for scope, node in bound:
        times[scope, node.name] = times.get((scope, node.name), 0) + 1
    repeated = [
        f"{label}:{node.lineno} {node.name} (bound {times[scope, node.name]} times in its scope)"
        for scope, node in bound
        if times[scope, node.name] > 1
    ]
    return too_long, repeated, len(tests)


@cache
def _test_files():
    found = {*(_ROOT / "tests").rglob("*.py"), *_ROOT.glob("connectors/**/tests/**/*.py")}
    return sorted(
        p
        for p in found
        if not any(part.startswith(".") or part == "site-packages" for part in p.relative_to(_ROOT).parts)
    )


@cache
def _scan_repo():
    too_long, repeated, count = [], [], 0
    for path in _test_files():
        long_here, repeated_here, n = check(path.read_text(encoding="utf-8"), str(path.relative_to(_ROOT)))
        too_long += long_here
        repeated += repeated_here
        count += n
    return too_long, repeated, count


def test_names_within_limit():
    too_long, _, _ = _scan_repo()
    assert not too_long, f"test names over {MAX_NAME} characters:\n" + "\n".join(too_long)


def test_names_unique_per_scope():
    _, repeated, _ = _scan_repo()
    assert not repeated, "names bound twice in one scope (the earlier one never runs):\n" + "\n".join(repeated)


def test_scan_sees_the_suite():
    _, _, count = _scan_repo()
    assert Path(__file__).resolve() in _test_files()
    assert count > 0


def test_limit_is_forty():
    assert MAX_NAME == 40


def test_check_limit_is_inclusive():
    at_limit = "def test_" + "x" * (MAX_NAME - 5) + "(): pass\n"
    over_limit = "def test_" + "x" * (MAX_NAME - 4) + "(): pass\n"
    assert check(at_limit)[0] == []
    assert len(check(over_limit)[0]) == 1


def test_check_flags_duplicate():
    _, repeated, _ = check("def test_a(): pass\n\ndef test_a(): pass\n")
    assert len(repeated) == 2


def test_check_flags_class_duplicate():
    _, repeated, _ = check("class TestOne:\n    def test_a(self): pass\n    def test_a(self): pass\n")
    assert len(repeated) == 2


def test_check_flags_class_rebind():
    source = "class TestA:\n    def test_a(self): pass\nclass TestA:\n    def test_b(self): pass\n"
    assert len(check(source)[1]) == 2


def test_check_flags_mixed_kinds():
    assert len(check("async def test_a(): pass\nclass test_a: pass\n")[1]) == 2
    assert len(check("def _helper(): pass\nasync def _helper(): pass\n")[1]) == 2


def test_check_flags_conditional_rebind():
    assert len(check("def test_a(): pass\nif True:\n    def test_a(): pass\n")[1]) == 2


def test_check_scopes_are_separate():
    source = (
        "def test_a(): pass\n"
        "class TestOne:\n    def test_a(self): pass\n"
        "class TestTwo:\n    def test_a(self): pass\n"
    )
    assert check(source)[1] == []


def test_check_skips_function_bodies():
    assert check("def test_a():\n    def helper(): pass\n    def helper(): pass\n")[1] == []
