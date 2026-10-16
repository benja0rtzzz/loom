"""The core and the connector packages stay apart (`connectors/CLAUDE.md`).

The packages under `connectors/` consume Loom: Loom's ADRs bind them, never
the reverse, and the core never depends on one. Checked on files alone, so
the core's suite needs no member installed:
- the workspace finds the members and sources each one, and `loom`, from
  itself;
- the core's wheel, dependencies and imports name no member;
- nothing under `src/loom/` or `docs/decisions/` mentions `connectors/` or a
  charter;
- every member names `loom` bare: the host app pins Loom, libraries don't;
- the suite's own member, `loom-tests`, is virtual and alone declares coverage;
- the code index is no member: `.mcp.json` registers its installed command.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from tests.test_conventions import _imported_top_level_names

_ROOT = Path(__file__).resolve().parent.parent
_TOML = tomllib.loads((_ROOT / "pyproject.toml").read_text())
_WHEEL = _TOML["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
_NEVER_NAMING = [_ROOT / "src" / "loom", _ROOT / "docs" / "decisions"]
_MENTION = re.compile(r"connectors/|\bcharters?\b", re.IGNORECASE)


def _toml(directory: Path) -> dict:
    return tomllib.loads((directory / "pyproject.toml").read_text())


def _members() -> list[Path]:
    globs = [g for g in _TOML["tool"]["uv"]["workspace"]["members"] if g.startswith("connectors/")]
    found = {d for g in globs for d in _ROOT.glob(g) if (d / "pyproject.toml").is_file()}
    return sorted(found)


def _packages(member: Path) -> set[str]:
    """The import names a member ships: its `src/<name>/` packages."""
    return {p.name for p in (member / "src").glob("*") if (p / "__init__.py").is_file()}


MEMBERS = _members()
_IDS = [m.relative_to(_ROOT).as_posix() for m in MEMBERS]
_NAMES = {canonicalize_name(_toml(m)["project"]["name"]) for m in MEMBERS}
_SUITE = _ROOT / "tests"
_IMPORTS = {name for m in MEMBERS for name in _packages(m)}


def _declared(pyproject: dict) -> list[Requirement]:
    """Every requirement a project declares: runtime, extras and groups."""
    project = pyproject.get("project", {})
    found = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        found += extra
    for group in pyproject.get("dependency-groups", {}).values():
        found += [r for r in group if isinstance(r, str)]
    return [Requirement(r) for r in found]


def _mentions(text: str) -> list[str]:
    return [m.group(0) for m in _MENTION.finditer(text)]


def test_workspace_finds_every_member_kind():
    # A glob that stopped matching would make every check below pass vacuously. The kinds are exactly the two
    # seams: a tool of Loom's own development is installed on the machine (`.mcp.json`), never a member.
    assert {m.parent.name for m in MEMBERS} == {"adapters", "providers"}
    assert all(_packages(m) for m in MEMBERS), {m.name: _packages(m) for m in MEMBERS}


def test_code_index_is_an_installed_command():
    """An outside tool, not a member: `.mcp.json` names its command as installed, with no path to a checkout or a
    home directory."""
    entry = json.loads((_ROOT / ".mcp.json").read_text())["mcpServers"]["code-index"]
    assert entry == {"type": "stdio", "command": "loom-code-index", "args": ["serve"]}


def test_no_file_names_the_old_code_index():
    """The index left the tree for its own repository: no tracked file names a package of it here. The pattern is
    spelled in parts, so this file passes the scan it runs."""
    old = re.compile("|".join(("connectors/" + "tools", "tools/" + "code-index", "loom-adapter-" + "code-index",
                               "loom_adapter_" + "code_index")).encode())
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=_ROOT, capture_output=True, check=True).stdout
    tracked = [_ROOT / p.decode() for p in listed.split(b"\0") if p]
    assert len(tracked) > 100, "the scan found no tree: it would pass vacuously"
    assert [p.relative_to(_ROOT) for p in tracked if p.is_file() and old.search(p.read_bytes())] == []


def test_lock_names_exactly_the_workspace():
    """A member that left the workspace leaves the lock too (`uv lock --offline` rewrites it)."""
    named = {canonicalize_name(n) for n in tomllib.loads((_ROOT / "uv.lock").read_text())["manifest"]["members"]}
    suite = canonicalize_name(_toml(_SUITE)["project"]["name"])
    assert named == {canonicalize_name(_TOML["project"]["name"]), suite, *_NAMES}


def test_members_are_workspace_sources():
    sources = _TOML["tool"]["uv"]["sources"]
    want = {"loom", *_NAMES}
    named = {canonicalize_name(k): v for k, v in sources.items()}
    assert {n: named.get(n) for n in want} == {n: {"workspace": True} for n in want}


def test_core_wheel_ships_no_member():
    shipped = {Path(p).name for p in _WHEEL}
    assert all(p.startswith("src/") for p in _WHEEL), _WHEEL
    assert not shipped & _IMPORTS, f"the core's wheel ships a connector: {shipped & _IMPORTS}"


def test_core_depends_on_no_member():
    named = {canonicalize_name(r.name) for r in _declared(_TOML)}
    members = _NAMES | {canonicalize_name(_toml(_SUITE)["project"]["name"])}
    assert not named & members, f"the core depends on a member: {sorted(named & members)}"


def test_core_imports_no_member():
    hits = {}
    for package in _WHEEL:
        for path in sorted((_ROOT / package).rglob("*.py")):
            found = _imported_top_level_names(path) & _IMPORTS
            if found:
                hits[path.relative_to(_ROOT).as_posix()] = sorted(found)
    assert not hits, f"the core imports a connector member: {hits}"


def test_core_never_names_connectors():
    hits = []
    for base in _NEVER_NAMING:
        files = [p for p in sorted(base.rglob("*")) if p.is_file() and "__pycache__" not in p.parts]
        assert files, f"{base} holds no file: the check would pass vacuously"
        for path in files:
            for word in _mentions(path.read_text(encoding="utf-8", errors="ignore")):
                hits.append(f"{path.relative_to(_ROOT)}: {word!r}")
    assert not hits, (
        "Loom's core text names a connector package or charter; Loom's ADRs bind "
        "connectors, never the reverse (connectors/CLAUDE.md):\n" + "\n".join(hits)
    )


@pytest.mark.parametrize(
    "text",
    ["see connectors/adapters/gmail", "the adapters CHARTER.md", "per its Charter", "two charters"],
)
def test_mention_check_catches_both(text):
    assert _mentions(text)


@pytest.mark.parametrize(
    "text", ["Tools and connectors sense and act", "a chartered course", "uncharted", "chart"]
)
def test_mention_check_spares_prose(text):
    assert not _mentions(text)


@pytest.mark.parametrize("member", MEMBERS, ids=_IDS)
def test_member_names_loom_bare(member):
    looms = [r for r in _declared(_toml(member)) if canonicalize_name(r.name) == "loom"]
    pinned = [str(r) for r in looms if r.url or r.specifier]
    assert not pinned, f"{member.name} pins loom: {pinned}; the host app pins Loom, a member names it bare"


def _names(pyproject: dict) -> set[str]:
    return {canonicalize_name(r.name) for r in _declared(pyproject)}


def test_suite_member_is_virtual():
    assert "tests" in _TOML["tool"]["uv"]["workspace"]["members"]
    assert _toml(_SUITE)["tool"]["uv"]["package"] is False, "the suite is never built"
    assert _toml(_SUITE)["project"]["name"] == "loom-tests"


def test_only_suite_member_has_coverage():
    projects = [_ROOT, _SUITE, *MEMBERS]
    declarers = [p.relative_to(_ROOT).as_posix() for p in projects if "coverage" in _names(_toml(p))]
    assert declarers == ["tests"], declarers


def test_lock_has_no_orphan_package():
    """Every package of the lock is reachable from a workspace member: `uv lock --check` accepts an orphan block."""
    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    blocks: dict[str, list[dict]] = {}
    for package in lock["package"]:
        blocks.setdefault(package["name"], []).append(package)
    todo, seen = list(lock["manifest"]["members"]), set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        for package in blocks[name]:
            groups = [package.get("dependencies", []), *package.get("optional-dependencies", {}).values(),
                      *package.get("dev-dependencies", {}).values()]
            todo += [dep["name"] for group in groups for dep in group]
    assert len(seen) > len(lock["manifest"]["members"]), "the walk left the members: it would pass vacuously"
    assert sorted(set(blocks) - seen) == []


def test_plain_sync_installs_no_coverage():
    # What a plain `uv sync` installs: the core, its dev group, and their
    # locked closure (extras followed only where a dependency names them).
    lock: dict[str, list[dict]] = {}
    for package in tomllib.loads((_ROOT / "uv.lock").read_text())["package"]:
        lock.setdefault(package["name"], []).append(package)
    (root,) = lock["loom"]
    todo = [*root["dependencies"], *root["dev-dependencies"]["dev"]]
    seen: set[str] = set()
    while todo:
        dep = todo.pop()
        for package in lock[dep["name"]]:
            extras = package.get("optional-dependencies", {})
            todo += [d for e in dep.get("extra", []) for d in extras[e]]
            if dep["name"] not in seen:
                todo += package.get("dependencies", [])
        seen.add(dep["name"])
    assert "pytest" in seen, "the walk lost the dev group: the check would pass vacuously"
    assert "coverage" not in seen


def test_suite_member_has_dev_tooling():
    # The suite command runs on the root's dev group, a coverage run on this
    # member alone; the same tooling in both keeps them one suite.
    dev = {str(Requirement(r)) for r in _TOML["dependency-groups"]["dev"]}
    own = {"loom", "coverage"}
    tooling = {str(r) for r in _declared(_toml(_SUITE)) if canonicalize_name(r.name) not in own}
    assert dev == tooling
