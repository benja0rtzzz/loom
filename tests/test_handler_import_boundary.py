"""Handler code never reaches Loom's data by import (ADR 0008 §1).

A handler gets Loom-owned things only as keywords Loom passes it (`workspace=`),
never by importing `loom.storage` or opening the SQLite file itself. This
is that rule as a test, so it is mechanism and not instruction (ADR 0007 §3):
it AST-scans every `.py` under the packaged handler roots -- `src/loom_finance`,
`src/loom_example`, `src/loom/tools` -- and fails, naming file and line, on an
import of `loom.storage` (absolute, or relative resolving to it) or of `sqlite3`.

Scope, honestly: imports only. A handler can still `open()` a path or import
dynamically, and a handler outside these roots is not scanned; the seam's
runtime half is not built (ADR 0008 Verify).
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
_HANDLER_ROOTS = [
    _SRC / "loom_finance",
    _SRC / "loom_example",
    _SRC / "loom" / "tools",
]
_FORBIDDEN = ("loom.storage", "sqlite3")


def _imported_names(source: str, package: list[str]) -> list[tuple[int, str]]:
    """Every dotted name `source` imports, as (line, name). A relative import is
    resolved against `package` (the importing module's package parts), and
    `from X import y` also yields `X.y`, so `from loom import storage` and
    `from .. import storage` resolve to `loom.storage`."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: max(0, len(package) - (node.level - 1))] if node.level else []
            target = ".".join(base + (node.module.split(".") if node.module else []))
            found.append((node.lineno, target))
            found.extend((node.lineno, f"{target}.{alias.name}") for alias in node.names)
    return found


def _forbidden_imports(source: str, package: list[str]) -> list[tuple[int, str]]:
    return [
        (line, name)
        for line, name in _imported_names(source, package)
        if any(name == bad or name.startswith(bad + ".") for bad in _FORBIDDEN)
    ]


def _scan(root: Path) -> list[str]:
    hits = []
    for path in sorted(root.rglob("*.py")):
        package = list(path.relative_to(_SRC).with_suffix("").parts[:-1])
        first_per_line: dict[int, str] = {}  # `from a import b` yields `a` and `a.b`: report one
        for line, name in _forbidden_imports(path.read_text(encoding="utf-8"), package):
            first_per_line.setdefault(line, name)
        rel = path.relative_to(_ROOT)
        hits += [f"{rel}:{line}: imports {name}" for line, name in first_per_line.items()]
    return hits


@pytest.mark.parametrize("root", _HANDLER_ROOTS, ids=lambda p: p.relative_to(_SRC).as_posix())
def test_handler_imports_no_storage(root):
    assert any(root.rglob("*.py")), f"{root} has no .py files: the guard would pass vacuously"
    hits = _scan(root)
    assert not hits, (
        "handler code reaches Loom-owned data by import (ADR 0008 §1: the handler "
        "gets what it needs as keywords Loom passes, e.g. `workspace=`):\n" + "\n".join(hits)
    )


def test_the_engines_handlers_are_scanned():
    """`spawn_child` and `report_to_parent` are bundle handlers like any other (ADR 0008 §1). They
    live in a module that imports no storage because it sits under a root this file scans: moved
    back beside the supervisor (`core.children`, which does import storage), this fails."""
    from loom.tools import children

    for handler in (children.spawn_child, children.report_to_parent):
        path = Path(inspect.getsourcefile(handler)).resolve()
        assert any(path.is_relative_to(root) for root in _HANDLER_ROOTS), f"{path} is not under a scanned handler root"
        assert path in set((_SRC / "loom" / "tools").rglob("*.py")), f"{path} would not be scanned"


@pytest.mark.parametrize(
    "source, package",
    [
        ("import sqlite3", ["loom_finance"]),
        ("import sqlite3.dbapi2 as db", ["loom_finance"]),
        ("from sqlite3 import connect", ["loom_finance"]),
        ("import loom.storage", ["loom_finance"]),
        ("import loom.storage.sqlite_backend", ["loom_finance"]),
        ("from loom.storage import SqliteStorageBackend", ["loom_finance"]),
        ("from loom import storage", ["loom_finance"]),
        ("from ..storage import SqliteStorageBackend", ["loom", "tools"]),
        ("from .. import storage", ["loom", "tools"]),
        ("from ...storage.workspace import workspace_dir", ["loom", "tools", "sub"]),
        ("def f():\n    import sqlite3\n", ["loom_example"]),
    ],
)
def test_the_scan_catches_every_spelling(source, package):
    assert _forbidden_imports(source, package)


@pytest.mark.parametrize(
    "source, package",
    [
        ("from ..errors import LoomError", ["loom", "tools"]),
        ("from . import files", ["loom", "tools"]),
        ("from .files import write_text_file", ["loom", "tools"]),
        ("from pathlib import Path\nimport json", ["loom_example"]),
        ("from loom import errors", ["loom_finance"]),
        ("import loom.storage_notes", ["loom_finance"]),
        ("from . import storage", ["loom_finance"]),
    ],
)
def test_the_scan_leaves_other_imports_alone(source, package):
    assert not _forbidden_imports(source, package)
