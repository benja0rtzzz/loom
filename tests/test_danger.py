"""What the maintainer decides and what is reviewed (`scripts/danger.py`): the classes a change touches, authority, harm.

The classes (`danger.CLASSES`) are read from spellings alone, so the first tests probe them with paths; `assess` and
`landing` then run against a throwaway git repo whose branches are the heads under test. A hold is a decision question
for the maintainer (b, c, e) and a flag a trigger for one blind review: `_CHANGES` gives every head its holds and its
flags, whole, and the rule tests below it each pin one rule of the split. Nothing here spawns the script; it is marked
`tooling` all the same, since a test of scripts/ belongs to that group (tests/tooling.py).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import danger  # noqa: E402
import kinds  # noqa: E402

pytestmark = pytest.mark.tooling

_MANIFEST = kinds.load_manifest(kinds.default_manifest_path())


# --- the classes: what a path is, from its spelling ---------------------------------------------------------


@pytest.mark.parametrize(("path", "classes"), [
    ("src/loom/contracts/bundle.py", ["schema"]),
    ("docs/protocols/module-routine.md", ["how we work"]), (".githooks/pre-commit", ["how we work"]),
    (".claude/agents/loom-judge.md", ["how we work"]), (".mcp.json", ["how we work"]),
    (".github/workflows/test.yml", ["how we work"]), ("scripts/tracker.sh", ["how we work"]),
    ("scripts/govlog.py", ["how we work"]), ("CLAUDE.md", ["how we work"]), ("kinds.toml", ["how we work"]),
    ("tests/budget.py", ["how we work"]), ("tests/tooling.py", ["how we work"]),
    ("tests/doors.py", ["how we work"]),  # the helper the gate tests stand on
    ("tests/conftest.py", ["how we work"]), ("tests/sub/conftest.py", ["how we work"]),
    ("tests/sub/deeper/conftest.py", ["how we work"]), ("tests/test_pr_doors.py", ["how we work"]),
    # what decides which tests run, and how a diff is read: a conftest anywhere, the runner configs, .gitattributes
    ("conftest.py", ["how we work"]), ("connectors/adapters/gmail/tests/conftest.py", ["how we work"]),
    ("src/loom/conftest.py", ["how we work"]), ("pytest.ini", ["how we work"]), ("tox.ini", ["how we work"]),
    ("setup.cfg", ["how we work"]), ("connectors/adapters/gmail/pytest.ini", ["how we work"]), (".gitattributes", ["how we work"]),
    ("connectors/adapters/gmail/.gitattributes", ["how we work"]), ("connectors/adapters/gmail/tox.ini", ["how we work"]),
    ("connectors/adapters/gmail/setup.cfg", ["how we work"]),
    ("docs/decisions/0001-x.md", ["decision text"]), ("DESIGN.md", ["decision text"]),
    ("pyproject.toml", ["dependencies"]), ("uv.lock", ["dependencies"]),
    ("connectors/adapters/gmail/pyproject.toml", ["dependencies"]),
    ("src/loom/secrets/store.py", ["credentials"]),
    # credentials by path: signing and project settings, and a connector's auth, oauth or token file
    ("hosts/ios/App.entitlements", ["credentials"]), ("hosts/ios/App.xcodeproj/project.pbxproj", ["credentials"]),
    ("hosts/ios/App.pbxproj", ["credentials"]), ("hosts/ios/App.xcodeproj/xcshareddata/x.xcscheme", ["credentials"]),
    ("hosts/ios/Signing.xcconfig", ["credentials"]), ("hosts/ios/Dev.mobileprovision", ["credentials"]),
    ("connectors/adapters/gmail/src/loom_adapter_gmail/auth.py", ["credentials"]),
    ("connectors/adapters/gmail/src/loom_adapter_gmail/oauth_flow.py", ["credentials"]),
    ("connectors/providers/x/src/token_store.py", ["credentials"]),
    ("src/loom/safety/registry.py", ["sensitive"]), ("src/loom/storage/db.py", ["sensitive"]),
    ("src/loom/audit/log.py", ["sensitive"]), ("src/loom/memory/m.py", ["sensitive"]),
    ("src/loom/config/loader.py", ["sensitive"]),
    # the connectors' architecture: its README of rules and the two seams' charters are decision text, not a sensitive path
    ("connectors/CLAUDE.md", ["decision text"]), ("connectors/adapters/CHARTER.md", ["decision text"]),
    ("connectors/providers/CHARTER.md", ["decision text"]),
    ("connectors/providers/apple-fm/native/build.sh", ["sensitive"]),
    ("connectors/adapters/gmail/src/loom_adapter_gmail/adapter.py", ["sensitive"]),
    ("connectors/adapters/gmail/src/loom_adapter_gmail/errors.py", ["sensitive"]),
])
def test_a_path_has_its_class(path, classes):
    assert danger.touches(path) == classes


@pytest.mark.parametrize("path", [
    "src/loom/core/loop.py", "README.md", "tests/test_core_loop.py", "tests/support.py", "tests/bundles/bundle.fleet.yaml",
    "docs/modules/api.md", "docs/schema.md", "src/loom/export/e.py", "connectors/adapters/kit/src/loom_tap_kit/checks.py",
    "connectors/adapters/gmail/CHARTER.md", "connectors/adapters/gmail/CLAUDE.md", "connectors/adapters/gmail/README.md",
    "connectors/adapters/gmail/src/loom_adapter_gmail/__init__.py",
    "src/loom/core/auth.py", "connectors/adapters/gmail/tests/test_auth.py", "hosts/ios/App.swift",
    "connectors/providers/apple-fm/native-notes/x.md", "connectors/providers/bridge-example/native/build.sh",
    "deploy/launchd/x.plist",
])
def test_everything_else_lands(path):
    assert danger.touches(path) == []


@pytest.mark.parametrize("path", [
    "CLAUDE.md.bak", "docs/CLAUDE.md", "DESIGN.md.bak", "docs/DESIGN.md", "kinds.toml.bak", "docs/kinds.toml", "src/kinds.toml",
    ".mcp.json.bak", "docs/.mcp.json", "sub/.mcp.json", "tests/budget.pyc", "tests/conftest.py.bak", "conftest.pyc",
    "pytest.ini.bak", "docs/pytest.inix", "setup.cfgx", ".gitattributes.bak", ".gitattributesx", "docs/tox.ini.orig",
    "hosts/ios/App.entitlementsx", "connectors/adapters/gmail/src/auth/__init__.py",
    ".claudex/a", ".claude-x/a", "scriptsx/a.sh", "docs/scripts/x.sh", "docs/protocolsx/p.md", "docs/decisionsx/0.md",
    "pyproject.tomlx", "uv.lock.bak", "src/loom/configx.py", "src/loom/storagex/a.py", "tests/test_core_loop.py",
    "connectors/adapters/gmail/src/loom_adapter_gmail/adapter.py.orig",
])
def test_a_near_miss_is_not_a_match(path):
    assert danger.touches(path) == []


@pytest.mark.parametrize(("path", "classes"), [
    ("Scripts/x.sh", ["how we work"]), (".Claude/settings.json", ["how we work"]), ("Claude.md", ["how we work"]),
    ("DOCS/protocols/x.md", ["how we work"]), ("docs/Protocols/x.md", ["how we work"]), (".GITHOOKS/pre-commit", ["how we work"]),
    ("Kinds.TOML", ["how we work"]), ("Tests/Budget.py", ["how we work"]), ("TESTS/TEST_PR_DOORS.PY", ["how we work"]),
    ("CONFTEST.PY", ["how we work"]), (".GitAttributes", ["how we work"]), ("Connectors/Adapters/Gmail/Src/AUTH.PY", ["credentials"]),
    ("Docs/Decisions/0001-x.md", ["decision text"]), ("Design.md", ["decision text"]),
    ("Pyproject.toml", ["dependencies"]), ("UV.LOCK", ["dependencies"]),
    ("SRC/Loom/Contracts/a.py", ["schema"]), ("src/loom/Secrets/s.py", ["credentials"]), ("src/loom/SAFETY/s.py", ["sensitive"]),
    ("scripts", ["how we work"]),  # the directory replaced by a file or a link
    ("ｓcripts/x.sh", []),  # a lookalike letter is not the letter
    ("scrıpts/x.sh", []),
])
def test_a_spelling_is_the_path_it_names(path, classes):
    """The maintainer's disk does not tell Docs/ from docs/: neither do the classes. A lookalike stays out."""
    assert danger.touches(path) == classes


def test_every_class_pattern_names_its_class():
    for name, patterns in danger.CLASSES.items():
        for pattern in patterns:
            path = pattern.replace("/**/", "/probe/deeper/").replace("*", "probe") + ("probe.py" if pattern.endswith("/") else "")
            assert name in danger.touches(path), (name, path)


def test_no_class_names_a_gone_connector():
    """A member that leaves the workspace takes its entries out of the table: the `connectors/` paths it names are
    concrete (the wildcard ones, such as `connectors/**/auth*`, name no file)."""
    named = [p for patterns in danger.CLASSES.values() for p in patterns if p.startswith("connectors/") and "*" not in p]
    assert named, "no connector path is named: the check would pass vacuously"
    assert [p for p in named if not (_ROOT / p).exists()] == []


def test_gate_tests_are_the_listed_files():
    gates = danger.GATE_TESTS
    assert "tests/test_pr_doors.py" in gates and "tests/budget.py" not in gates and "tests/conftest.py" not in gates
    assert all(danger.touches(p) == ["how we work"] for p in gates)


# --- harm: the signals ----------------------------------------------------------------------------------

_FIT = {
    "features": list(danger.FEATURES), "intercept": -2.0, "line": 0.4, "churn": {"window": 10, "min": 3},
    "weights": {"contracts_or_config": 1.5, "churn": 1.0, "feature": 1.0, "mutation_unproven": 0.0},
    "noncode": [20, 0], "history": True,
}


@pytest.mark.parametrize(("path", "code"), [
    ("src/loom/core/a.py", True), ("scripts/x.sh", True), ("kinds.toml", True), ("pyproject.toml", True),
    ("tests/test_a.py", False), ("uv.lock", False), ("docs/schema.md", False), ("README.md", False),
    ("docs/decisions/0001-a.md", False), (".claude/agents/loom-judge.md", False), ("tests/bundles/x.yaml", False),
    ("gone/removed.py", True), ("gone/removed.md", False), ("CLAUDE.md", False), ("LICENSE", False),
    ("docs/decisions/README.md", False),
])
def test_code_is_read_from_the_kinds(path, code):
    assert (danger.role(_MANIFEST, path) == "code") is code


def _features(paths, new_code=False, window=(), mutation=None):
    return danger.features(_MANIFEST, paths, new_code, window, mutation, {"window": 10, "min": 3})


def test_churn_needs_the_minimum():
    hot = [{"src/a.py"}, {"src/a.py", "src/b.py"}, set(), {"src/a.py"}]
    assert _features(["src/a.py"], window=hot)[0]["churn"] == 1
    assert _features(["src/a.py"], window=hot[:2])[0]["churn"] == 0
    assert _features(["src/b.py"], window=hot)[0]["churn"] == 0
    assert _features(["README.md"], window=[{"README.md"}] * 5)[0]["churn"] == 0, "prose is not code"


def test_signals_read_the_diff():
    x, code = _features(["src/loom/contracts/a.py", "README.md"], new_code=True, mutation="survived")
    assert (x, code) == ({"contracts_or_config": 1, "churn": 0, "feature": 1, "mutation_unproven": 1}, True)
    assert _features(["src/loom/config/a.py"])[0]["contracts_or_config"] == 1
    assert _features(["src/a.py"], mutation="killed")[0]["mutation_unproven"] == 0
    assert _features(["src/a.py"], mutation="none")[0]["mutation_unproven"] == 1
    assert _features(["README.md", "tests/test_a.py"]) == (
        {"contracts_or_config": 0, "churn": 0, "feature": 0, "mutation_unproven": 0}, False)


def test_probability_adds_the_weights():
    none = dict.fromkeys(danger.FEATURES, 0)
    assert danger.probability(_FIT, none) == pytest.approx(0.1192, abs=1e-4)
    two = {**none, "churn": 1, "feature": 1}
    assert danger.probability(_FIT, two) == pytest.approx(0.5)
    assert danger.probability(_FIT, {**none, "contracts_or_config": 1}) < _FIT["line"] < danger.probability(_FIT, two)


def test_load_fit_names_what_is_wrong(tmp_path):
    good = tmp_path / "fit.json"
    good.write_text(json.dumps(_FIT))
    assert danger.load_fit(good)["line"] == 0.4
    with pytest.raises(danger.FitError, match="cannot be read"):
        danger.load_fit(tmp_path / "missing.json")
    good.write_text(json.dumps({**_FIT, "features": ["other"]}))
    with pytest.raises(danger.FitError, match="not the fit this script reads"):
        danger.load_fit(good)
    assert danger.load_fit(Path(danger.__file__).with_name("danger-fit.json"))["features"] == list(danger.FEATURES)


# --- assess: the git plumbing ------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e.x", "-c", "commit.gpgsign=false",
                           "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _write(repo: Path, files: dict[str, str | None]) -> None:
    """Write `files` (a None deletes) and stage everything."""
    for name, text in files.items():
        if text is None:
            (repo / name).unlink()
            continue
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "add", "-A")


# What the verdicts read: the CLASSES table, the caps and deny rules of the gates, the manifests, the decision text, the
# stores. `tests/test_hooks.py` is a gate test file (the real table beside danger.py lists it).
_DENY = json.dumps({"permissions": {"deny": ["Bash(git commit:*)", "Bash(gh pr merge:*)"]}}, indent=1) + "\n"
_CASES = ('import pytest\n\n\ndef test_keep():\n    pass\n\n\ndef test_drop():\n    pass\n\n\n'
          '@pytest.mark.parametrize("n", [1, 2, 3])\ndef test_rows(n):\n    assert n\n')
_CLASSES = 'CLASSES = {{"how we work": ({}), "sensitive": ("src/a/",)}}\n'
_DANGER = _CLASSES.format('"scripts/", "kinds.toml"') + 'PROSE = ("docs/protocols/", "CLAUDE.md")\n'
_GATES = {
    "scripts/danger.py": _DANGER,
    "tests/budget.py": "CPU_SECONDS = {PRODUCT: 80.0, TOOLING: 170.0}\nMIN_ITEMS = 100\n",
    "scripts/pr_land.py": "MAX_DECISION_WORDS = 300\nCPU_FLAG_PERCENT = 85\n",
    "scripts/tracker.py": "MAX_WORDS = 400\nWHY_MIN = 200\n",
    "kinds.toml": "[kind.adr]\nper_file = 1500\n",
    ".claude/settings.json": _DENY,
    "scripts/tracker-guard.sh": 'deny "a"\ndeny "b"\n',
    "pyproject.toml": '[project]\nname = "x"\ndependencies = ["pytest>=8"]\n',
    "uv.lock": '[[package]]\nname = "pytest"\nversion = "8.0"\nsource = { registry = "https://pypi.org/simple" }\n'
               'wheels = [{ hash = "sha256:aa" }]\n\n[[package]]\nname = "loom"\nversion = "0.1"\nsource = { editable = "." }\n',
    "docs/protocols/p.md": "A rule.\n", "CLAUDE.md": "A convention.\n", "docs/decisions/0001-x.md": "# 0001 — X\n\n1. A rule.\n",
    "src/loom/secrets/s.py": "x = 1\n", "src/loom/storage/db.py": 'SQL = "SELECT 1"\n',
    "src/loom/core/net.py": 'URL = "https://api.known.org/v1"\n', "tests/test_cases.py": _CASES,
    "src/loom/core/cite.py": '# ADR 0004: ties break by insertion order\nx = 1\n',
}
_ADR5 = "# 0005 — W\n\n1. First rule\nholds here.\n2. Second rule.\n\n## Verify\n\nA test.\n"
_MANY = "".join(f"def test_{n}():\n    pass\n\n\n" for n in ("one", "two", "three", "four", "five"))
_KLASS = "import pytest\n\n\nclass TestK:\n    def test_k(self):\n        pass\n"
_ONE = "def test_one():\n    assert 1 + 1 == 2\n"
_TWO = 'def test_two():\n    assert "a".upper() == "A"\n'
_MOVES = _ONE + "\n\n" + _TWO
_TARGET = "def test_target():\n    assert [] == []\n"
_TOOL_CASE = 'def test_tool():\n    assert str(1) == "1"\n'
_SKIPPED = "import pytest\n\npytestmark = pytest.mark.skip\n\n\ndef test_a():\n    pass\n"
_HELPERS = ("import pytest\n\n\n@pytest.fixture\ndef conn():\n    return make_connection()\n\n\ndef check(value):\n"
            "    assert value == 1\n\n\ndef test_uses(conn):\n    check(1)\n")
_CONTRACT = 'class A(BaseModel):\n    """Doc."""\n\n    name: str\n    n: int = 3  # three\n'
_BASE = {
    "README.md": "hello\nhttps://www.googleapis.com/ is a known host\nDocs live at docs.known-site.org.\nSee api.near.org.attacker.io.\nMixed: Docs.Case-Site.org.\n", "src/loom/core/a.py": "x = 0\n",
    "src/loom/core/big.py": "".join(f"VALUE_{i} = {i}\n" for i in range(20)), "scripts/a-tool.sh": "CAP=3\necho hi\n",
    "src/loom/contracts/m.py": _CONTRACT, "DESIGN.md": "A seam is one door.\nTwo wraps.\n",
    "tests/test_hooks.py": "def test_a():\n    pass\n", "src/loom/core/tests/hidden.py": "x = 1\n",
    "tests/test_plain.py": "def test_a():\n    pass\n", "docs/decisions/0005-w.md": _ADR5, "tests/test_kinds.py": _MANY,
    "connectors/CLAUDE.md": "A seam is one door.\nTwo wraps.\n", "connectors/adapters/CHARTER.md": "A seam is one door.\nTwo wraps.\n",
    "connectors/providers/CHARTER.md": "A seam is one door.\nTwo wraps.\n",
    "tests/test_klass.py": _KLASS, "tests/test_helpers.py": _HELPERS, "assets/blob.bin": "https://bin-site.org/\0\n",
    "tests/test_skipped.py": _SKIPPED, "tests/test_moves.py": _MOVES, "tests/test_target.py": _TARGET,
    "connectors/tool/tests/test_tool.py": _TOOL_CASE + '\n\ndef test_other():\n    assert int("2") == 2\n', **_GATES,
}
_HEADS = {
    "prose": ("docs(unit): note", {"README.md": "hello again\n"}),
    "contract_doc": ("docs(unit): doc", {"src/loom/contracts/m.py": _CONTRACT.replace("Doc.", "More.")}),
    "contract_code": ("fix(unit): default", {"src/loom/contracts/m.py": _CONTRACT.replace("= 3", "= 4")}),
    "hot_feature": ("feat(unit): more", {"src/loom/core/a.py": "x = 9\n\n\ndef added():\n    return 1\n"}),
    "hot_fix": ("fix(unit): more", {"src/loom/core/a.py": "x = 8\n"}),
    "hot_feature_as_fix": ("fix(unit): more", {"src/loom/core/a.py": "x = 9\n\n\ndef added():\n    return 1\n"}),
    "hot_fix_as_feat": ("feat(unit): more", {"src/loom/core/a.py": "x = 8\n"}),
    "lock_only": ("chore(unit): lock", {"uv.lock": _GATES["uv.lock"].replace("8.0", "9.0")}),
    "new_file": ("feat(unit): a file", {"src/loom/core/new.py": "y = 1\n"}),
    "new_doc": ("docs(unit): add notes", {"docs/note.md": "words\n", "docs/modules/new.md": "words\n"}),
    "script": ("fix(unit): cap", {"scripts/a-tool.sh": "CAP=4\necho hi\n"}),
    "design_word": ("docs(unit): words", {"DESIGN.md": "A seam is two doors.\nTwo wraps.\n"}),
    "design_rewrap": ("docs(unit): wrap", {"DESIGN.md": "A seam is one door. Two\nwraps.\n"}),
    "test_only": ("test(unit): hollow", {"tests/test_hooks.py": "def test_a():\n    assert 1\n"}),
    "hidden_new": ("fix(unit): add", {"src/loom/core/tests/new.py": "y = 1\n"}),
    "hidden_def": ("fix(unit): add", {"src/loom/core/tests/hidden.py": "x = 1\n\ndef added():\n    return 1\n"}),
    "real_tests": ("fix(unit): add", {
        "tests/test_added.py": "def test_a():\n    pass\n", "connectors/tool/tests/test_new.py": "def test_b():\n    pass\n",
        "tests/test_plain.py": "def test_a():\n    pass\n\n\ndef test_extra():\n    pass\n"}),
}
_LAND = "MAX_DECISION_WORDS = {}\nCPU_FLAG_PERCENT = 85\n"
_TRACKER = "MAX_WORDS = {}\nWHY_MIN = {}\n"
_BUDGET = "CPU_SECONDS = {{PRODUCT: 80.0, TOOLING: {}}}\nMIN_ITEMS = {}\n"
_PYPROJECT = '[project]\nname = "x"\ndependencies = [{}]\n'
_PACKAGE = '\n[[package]]\nname = "ruff"\nversion = "0.5"\nsource = {}\nwheels = [{{ hash = "sha256:dd" }}]\n'
_LOCK = ('[[package]]\nname = "pytest"\nversion = "8.0"\nsource = {{ registry = "{}" }}\nwheels = [{{ hash = "{}" }}]\n'
         '\n[[package]]\nname = "loom"\nversion = "0.1"\nsource = {{ editable = "." }}\n')
_ROWS = _CASES.replace("[1, 2, 3]", "{}")
_STORE = 'SQL = "SELECT 1"\n'
_NET = 'URL = "https://api.known.org/v1"\n'
_GMAIL = "connectors/adapters/gmail/src/loom_adapter_gmail/scopes.py"
_AUTH = "connectors/adapters/gmail/src/loom_adapter_gmail/auth.py"
_SCOPE = "scopes = ['https://www.googleapis.com/auth/gmail.readonly']\n"
_READ = "the scope https://www.googleapis.com/auth/gmail.readonly"


def _b(*paths: str) -> tuple[str, str]:
    return "b", f"changes how we work in {', '.join(paths)}"


def _c(what: str) -> tuple[str, str]:
    return "c", f"changes the decision text of {what}"


def _e(what: str) -> tuple[str, str]:
    return "e", f"gives Loom new access: {what}"


def _ref(*paths: str) -> str:
    return f"changes referee code in {', '.join(paths)}"


def _lost(path: str, *names: str) -> str:
    return f"removes or changes the test cases {', '.join(names)} in {path}"


def _host(host: str, path: str) -> str:
    return f"adds the outside host {host} in {path}"


def _drop(hit: str, path: str) -> str:
    return f"adds a destructive store change ({hit}) in {path}"


def _sens(*paths: str) -> str:
    return f"touches the sensitive paths {', '.join(paths)}"


def _skip(path: str, stmt: str) -> str:
    return f"adds a module-level skip to {path}: {stmt}"


_DB = "src/loom/storage/db.py"
_NETPY = "src/loom/core/net.py"
_PEND = "changes dependencies in uv.lock: adds ruff 0.5; takes ruff 0.5 from a source other than the default registry"

# head -> (files, the holds, the flags) the landing reads there; a None deletes the file, and holds are (letter, sentence).
# A hold is the maintainer's decision (b: how we work in prose, or a gate's number loosened; c: decision text; e: new
# access) and nothing else; every other signal is a flag, a review trigger. Every head is a `feat(` commit so no
# type/diff mismatch rides along, and each refusal has its tightening or neighbour beside it.
_CHANGES = {
    # the schema and the referee code are flags, however small: no hold
    "schema": ({"src/loom/contracts/m.py": _CONTRACT.replace("= 3", "= 4")}, [], ["changes the schema in src/loom/contracts/m.py"]),
    "script": ({"scripts/a-tool.sh": "CAP=4\necho hi\n"}, [], [_ref("scripts/a-tool.sh")]),
    "hook": ({".claude/hooks/h.sh": "x\n"}, [], [_ref(".claude/hooks/h.sh")]),
    "agent_not_prose": ({".claude/agents/a.json": "{}\n"}, [], [_ref(".claude/agents/a.json")]),
    "script_deleted": ({"scripts/a-tool.sh": None}, [], [_ref("scripts/a-tool.sh")]),
    "script_moved_out": ({"scripts/a-tool.sh": None, "src/loom/core/a-tool.sh": "CAP=3\necho hi\n"}, [], [_ref("scripts/a-tool.sh")]),
    "script_bad_byte": ({"scripts/\udcff.sh": "x\n"}, [], [_ref("'scripts/\\udcff.sh'")]),
    "conftest_root": ({"conftest.py": "import pytest\n"}, [], [_ref("conftest.py")]),
    "conftest_member": ({"connectors/adapters/gmail/tests/conftest.py": "x = 1\n"}, [],
                        [_ref("connectors/adapters/gmail/tests/conftest.py")]),
    "conftest_edited": ({"tests/conftest.py": "x = 1\n"}, [], [_ref("tests/conftest.py")]),
    "pytest_ini": ({"pytest.ini": "[pytest]\naddopts = --collect-only\n"}, [], [_ref("pytest.ini")]),
    "gitattributes": ({".gitattributes": "*.py -diff\n"}, [], [_ref(".gitattributes")]),
    "guard_edited": ({"scripts/tracker-guard.sh": 'deny "a"\n'}, [], [_ref("scripts/tracker-guard.sh")]),
    # how we work in prose is the maintainer's: the protocols, CLAUDE.md, the agents; a spelling in another case too
    "protocol": ({"docs/protocols/p.md": "A rule.\n\nAnother.\n"}, [_b("docs/protocols/p.md")], []),
    "claude_md": ({"CLAUDE.md": "A convention. Another.\n"}, [_b("CLAUDE.md")], []),
    "agent_prose": ({".claude/agents/a.md": "x\n"}, [_b(".claude/agents/a.md")], []),
    "prose_and_referee": ({"docs/protocols/p.md": "A rule.\n\nAnother.\n", "scripts/a-tool.sh": "CAP=4\necho hi\n"},
                          [_b("docs/protocols/p.md")], [_ref("scripts/a-tool.sh")]),
    "case_variants": ({"Scripts/x.sh": "x\n", ".Claude/settings.json": "{}\n", "Claude.md": "x\n", "DOCS/protocols/x.md": "x\n"},
                      [_b("Claude.md", "DOCS/protocols/x.md")], [_ref(".Claude/settings.json", "Scripts/x.sh")]),
    "lookalikes_land": ({"CLAUDE.md.bak": "x\n", "DESIGN.md.bak": "x\n", "docs/CLAUDE.md": "x\n", "docs/protocolsx/p.md": "x\n",
                         "kinds.toml.bak": "x\n", "tests/budget.pyc": "x\n"}, [], []),
    # a gate's number loosened is a hold, named old to new, and its file is referee code too: a cap raised or removed, a
    # minimum lowered; a cap lowered or a minimum raised is neither
    "budget_raised": ({"tests/budget.py": _BUDGET.format(200.0, 100)},
                      [("b", "raises the tooling budget from 170 s to 200 s")], [_ref("tests/budget.py")]),
    "min_items_raised": ({"tests/budget.py": _BUDGET.format(170.0, 200)},
                         [("b", "raises the fewest tests of a group its budget judges from 100 to 200")], [_ref("tests/budget.py")]),
    "budget_lowered": ({"tests/budget.py": _BUDGET.format(100.0, 50)}, [], [_ref("tests/budget.py")]),
    "cap_removed": ({"scripts/pr_land.py": "CPU_FLAG_PERCENT = 85\n"},
                    [("b", "removes the most words in a decision for the maintainer (it was 300)")], [_ref("scripts/pr_land.py")]),
    "minimum_lowered": ({"scripts/tracker.py": _TRACKER.format(400, 100)},
                        [("b", "lowers the fewest characters in a goal's Why section from 200 to 100")], [_ref("scripts/tracker.py")]),
    "minimum_raised": ({"scripts/tracker.py": _TRACKER.format(400, 300)}, [], [_ref("scripts/tracker.py")]),
    "cap_lowered": ({"scripts/pr_land.py": _LAND.format(200)}, [], [_ref("scripts/pr_land.py")]),
    "max_words_raised": ({"scripts/tracker.py": _TRACKER.format(500, 200)},
                         [("b", "raises the most words in a goal issue from 400 to 500")], [_ref("scripts/tracker.py")]),
    "kinds_raised": ({"kinds.toml": "[kind.adr]\nper_file = 1600\n"},
                     [("b", "raises the word limit of one ADR from 1500 to 1600")], [_ref("kinds.toml")]),
    "kinds_lowered": ({"kinds.toml": "[kind.adr]\nper_file = 1000\n"}, [], [_ref("kinds.toml")]),
    "kinds_glob_added": ({"kinds.toml": "[kind.adr]\nper_file = 1500\n[kind.x]\nglobs = [\"x/*\"]\n"}, [], [_ref("kinds.toml")]),
    "kinds_removed": ({"kinds.toml": "[kind.x]\nglobs = [\"x/*\"]\n"},
                      [("b", "removes the word limit of one ADR (it was 1500)")], [_ref("kinds.toml")]),
    # a gate taken out names itself for the reviewer: a class path, a prose path, a deny rule
    "class_narrowed": ({"scripts/danger.py": _CLASSES.format('"scripts/",') + _DANGER.splitlines(True)[-1]}, [],
                       [_ref("scripts/danger.py"), "takes kinds.toml out of the how we work class in scripts/danger.py"]),
    "prose_narrowed": ({"scripts/danger.py": _CLASSES.format('"scripts/", "kinds.toml"') + 'PROSE = ("docs/protocols/",)\n'}, [],
                       [_ref("scripts/danger.py"), "takes CLAUDE.md out of the how we work prose class in scripts/danger.py"]),
    "class_widened": ({"scripts/danger.py": _CLASSES.format('"scripts/", "kinds.toml", "docs/"') + _DANGER.splitlines(True)[-1]}, [],
                      [_ref("scripts/danger.py")]),
    "deny_removed": ({".claude/settings.json": json.dumps({"permissions": {"deny": ["Bash(git commit:*)"]}})}, [],
                     [_ref(".claude/settings.json"), "removes the deny rule Bash(gh pr merge:*) from .claude/settings.json"]),
    "deny_added": ({".claude/settings.json": json.dumps({"permissions": {"deny": [
        "Bash(git commit:*)", "Bash(gh pr merge:*)", "Bash(git push:*)"]}})}, [], [_ref(".claude/settings.json")]),
    # a gate test file is referee code, and its cases are test cases like any other: removed or changed, flagged (no hold)
    "gate_file_added": ({"tests/test_hooks.py": "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"}, [], [_ref("tests/test_hooks.py")]),
    "gate_file_skipped": ({"tests/test_hooks.py": "import pytest\n\npytestmark = pytest.mark.skip\n\n\ndef test_a():\n    pass\n"}, [],
                          [_ref("tests/test_hooks.py"), _skip("tests/test_hooks.py", "pytestmark = pytest.mark.skip")]),
    "gate_cases_and_skip": ({"tests/test_hooks.py": "import pytest\n\npytestmark = pytest.mark.skip\n\n\ndef test_b():\n    assert 1\n"}, [],
                            [_ref("tests/test_hooks.py"), _lost("tests/test_hooks.py", "test_a"),
                             _skip("tests/test_hooks.py", "pytestmark = pytest.mark.skip")]),
    # PT-3: every removed case of a gate test is named, not two of them and a count
    "gate_many_removed": ({"tests/test_kinds.py": None}, [],
                          [_ref("tests/test_kinds.py"),
                           _lost("tests/test_kinds.py", "test_five", "test_four", "test_one", "test_three", "test_two")]),
    "gate_class_skipped": ({"tests/test_hooks.py": "import pytest\n\n\n@pytest.mark.skip\nclass TestA:\n    def test_a(self):\n        pass\n"}, [],
                           [_ref("tests/test_hooks.py"), _lost("tests/test_hooks.py", "test_a")]),
    "gate_case_removed": ({"tests/test_hooks.py": "x = 1\n"}, [], [_ref("tests/test_hooks.py"), _lost("tests/test_hooks.py", "test_a")]),
    "gate_case_changed": ({"tests/test_hooks.py": "def test_a():\n    assert 1\n"}, [],
                          [_ref("tests/test_hooks.py"), _lost("tests/test_hooks.py", "test_a")]),
    "gate_file_deleted": ({"tests/test_hooks.py": None}, [], [_ref("tests/test_hooks.py"), _lost("tests/test_hooks.py", "test_a")]),
    "gate_case_moved": ({"tests/test_hooks.py": "x = 1\n", "tests/test_fresh.py": "def test_a():\n    pass\n"}, [], [_ref("tests/test_hooks.py")]),
    # c: decision text by its words, named for its ADR
    "design_word": ({"DESIGN.md": "A seam is two doors.\nTwo wraps.\n"}, [_c("DESIGN.md")], []),
    "design_rewrap": ({"DESIGN.md": "A seam is one door. Two\nwraps.\n"}, [], []),
    "design_case": ({"Design.md": "new rules\n"}, [_c("Design.md")], []),
    # c: a charter or the connectors' CLAUDE.md is architecture, held by its words like an ADR; a member's own file is not
    "charter_word": ({"connectors/adapters/CHARTER.md": "A seam is two doors.\nTwo wraps.\n"}, [_c("connectors/adapters/CHARTER.md")], []),
    "charter_rewrap": ({"connectors/adapters/CHARTER.md": "A seam is one door. Two\nwraps.\n"}, [], []),
    "charter_providers_word": ({"connectors/providers/CHARTER.md": "A seam is two doors.\nTwo wraps.\n"},
                               [_c("connectors/providers/CHARTER.md")], []),
    "connectors_claude_word": ({"connectors/CLAUDE.md": "A seam is two doors.\nTwo wraps.\n"}, [_c("connectors/CLAUDE.md")], []),
    "member_charter_lands": ({"connectors/adapters/gmail/CHARTER.md": "A seam is two doors.\n"}, [], []),
    "adr_word": ({"docs/decisions/0001-x.md": "# 0001 — X\n\n1. A new rule.\n"}, [_c("ADR 0001")], []),
    "adr_rewrap": ({"docs/decisions/0001-x.md": "# 0001 — X\n\n1. A\nrule.\n"}, [], []),
    # c: the same words, other structure
    "adr_reflowed": ({"docs/decisions/0005-w.md": _ADR5.replace("First rule\nholds here.", "First rule holds\nhere.").replace("A test.", "A\ntest.")}, [], []),
    "adr_rules_joined": ({"docs/decisions/0005-w.md": "# 0005 — W\n\n1. First rule\nholds here. 2. Second rule.\n\n## Verify\n\nA test.\n"},
                         [_c("ADR 0005")], []),
    "adr_heading_demoted": ({"docs/decisions/0005-w.md": _ADR5.replace("## Verify", "### Verify")}, [_c("ADR 0005")], []),
    "adr_heading_joined": ({"docs/decisions/0005-w.md": _ADR5.replace("## Verify\n\n", "## Verify ")}, [_c("ADR 0005")], []),
    "adr_into_code": ({"docs/decisions/0005-w.md": _ADR5.replace("\nA test.", "\n    A test.")}, [_c("ADR 0005")], []),
    "adr_into_a_quote": ({"docs/decisions/0005-w.md": _ADR5.replace("\nA test.", "\n> A test.")}, [_c("ADR 0005")], []),
    "adr_rule_to_bullet": ({"docs/decisions/0005-w.md": _ADR5.replace("2. Second", "- Second")}, [_c("ADR 0005")], []),
    "adr_crlf": ({"docs/decisions/0005-w.md": _ADR5.replace("\n", "\r\n")}, [_c("ADR 0005")], []),
    "adr_bad_byte": ({"docs/decisions/0009-\udcff.md": "# 0009 — Z\n\n1. A rule.\n"}, [_c("ADR 0009")], []),
    "adr_new": ({"docs/decisions/0002-y.md": "# 0002 — Y\n\n1. A rule.\n"}, [_c("ADR 0002")], []),
    "adr_case": ({"Docs/Decisions/0003-z.md": "# 0003 — Z\n\n1. A rule.\n"}, [_c("ADR 0003")], []),
    "adr_readme": ({"docs/decisions/README.md": "How to write one.\n"}, [_c("docs/decisions/README.md")], []),
    # d: a dependency is a flag, however it changes; what it adds, removes or re-pins is named
    "dep_added": ({"pyproject.toml": _PYPROJECT.format('"pytest>=8", "ruff>=0.5"')}, [],
                  ["changes dependencies in pyproject.toml: adds ruff>=0.5"]),
    "dep_removed": ({"pyproject.toml": _PYPROJECT.format("")}, [], ["changes dependencies in pyproject.toml: removes pytest>=8"]),
    "dep_repinned": ({"pyproject.toml": _PYPROJECT.format('"pytest>=9"')}, [],
                     ["changes dependencies in pyproject.toml: adds pytest>=9; removes pytest>=8"]),
    "lock_repinned": ({"uv.lock": _GATES["uv.lock"].replace("8.0", "9.0").replace("sha256:aa", "sha256:cc")}, [],
                      ["changes dependencies in uv.lock: adds pytest 9.0; removes pytest 8.0"]),
    "member_manifest": ({"connectors/adapters/gmail/pyproject.toml": _PYPROJECT.format('"requests"')}, [],
                        [_ref("connectors/adapters/gmail/pyproject.toml"),
                         "changes dependencies in connectors/adapters/gmail/pyproject.toml: adds requests; and other entries of the file"]),
    "manifest_case": ({"Sub/PyProject.toml": _PYPROJECT.format('"x"')}, [],
                      [_ref("Sub/PyProject.toml"), "changes dependencies in Sub/PyProject.toml: adds x; and other entries of the file"]),
    "manifest_lookalike": ({"mypyproject.toml": "[x]\na = 1\n"}, [], []),
    "manifest_comment": ({"pyproject.toml": '# a comment\n' + _PYPROJECT.format('"pytest>=8"')}, [],
                         ["changes pyproject.toml, with no dependency entry moved"]),
    "group_added": ({"pyproject.toml": _PYPROJECT.format('"pytest>=8"') + '[dependency-groups]\ndev = ["ruff"]\n'}, [],
                    ["changes dependencies in pyproject.toml: adds ruff"]),
    "optional_added": ({"pyproject.toml": _PYPROJECT.format('"pytest>=8"') + '[project.optional-dependencies]\nextra = ["ruff"]\n'}, [],
                       ["changes dependencies in pyproject.toml: adds ruff"]),
    "lock_registry_added": ({"uv.lock": _GATES["uv.lock"] + _PACKAGE.format('{ registry = "https://pypi.org/simple" }')}, [],
                            ["changes dependencies in uv.lock: adds ruff 0.5"]),
    "manifest_unreadable": ({"pyproject.toml": "[project\n"}, [], [_ref("pyproject.toml"), "changes dependencies in pyproject.toml (it does not parse)"]),
    "manifest_other_entry": ({"pyproject.toml": _PYPROJECT.format('"pytest>=8"') + "[tool.uv]\nindex-strategy = \"unsafe-best-match\"\n"}, [],
                             [_ref("pyproject.toml"), "changes pyproject.toml beyond its dependency entries"]),
    "manifest_dep_and_other": ({"pyproject.toml": _PYPROJECT.format('"pytest>=8", "ruff"') + "[tool.pytest]\nx = 1\n"}, [],
                               [_ref("pyproject.toml"), "changes dependencies in pyproject.toml: adds ruff; and other entries of the file"]),
    "lock_source_swapped": ({"uv.lock": _LOCK.format("https://evil.example/simple", "sha256:aa")}, [],
                            ["changes dependencies in uv.lock: changes the source or hashes of pytest 8.0"]),
    "lock_hash_swapped": ({"uv.lock": _LOCK.format("https://pypi.org/simple", "sha256:bb")}, [],
                          ["changes dependencies in uv.lock: changes the source or hashes of pytest 8.0"]),
    "lock_git_added": ({"uv.lock": _GATES["uv.lock"] + _PACKAGE.format('{ git = "https://github.com/e/ruff" }')}, [], [_PEND]),
    "lock_index_added": ({"uv.lock": _GATES["uv.lock"] + _PACKAGE.format('{ registry = "https://evil.example/simple" }')}, [], [_PEND]),
    "lock_path_added": ({"uv.lock": _GATES["uv.lock"] + _PACKAGE.format('{ path = "../ruff" }')}, [], [_PEND]),
    "lock_requires_python": ({"uv.lock": 'requires-python = ">=3.9"\n' + _GATES["uv.lock"]}, [], ["changes uv.lock beyond its dependency entries"]),
    # e: new access, said as what Loom can reach: a scope or a signing setting added outside tests and how we work, by name
    "secrets": ({"src/loom/secrets/s.py": "x = 2\n"}, [_e("credential handling in src/loom/secrets/s.py")], []),
    "scope_added": ({_GMAIL: _SCOPE}, [_e(f"{_READ} in {_GMAIL}")], []),
    "signing_added": ({"hosts/ios/signing.txt": "\t\t\tDEVELOPMENT_TEAM = ABCDE12345;\n"},
                      [_e("the Apple signing setting DEVELOPMENT_TEAM in hosts/ios/signing.txt")], []),
    # D39: each signing setting and scope the extras read, beside the paths that say it
    "sign_identity": ({"hosts/ios/signing.txt": "CODE_SIGN_IDENTITY = iPhone Developer\n"},
                      [_e("the Apple signing setting CODE_SIGN_IDENTITY in hosts/ios/signing.txt")], []),
    "sign_profile": ({"hosts/ios/signing.txt": "PROVISIONING_PROFILE_SPECIFIER = dev\n"},
                     [_e("the Apple signing setting PROVISIONING_PROFILE_SPECIFIER in hosts/ios/signing.txt")], []),
    "scope_mail": ({_GMAIL: "SCOPES = ['https://mail.google.com/']\n"}, [_e(f"the scope https://mail.google.com/ in {_GMAIL}")],
                   [_host("mail.google.com", _GMAIL)]),
    "scope_mail_read": ({_GMAIL: "SCOPES = ['Mail.ReadWrite']\n"}, [_e(f"the scope Mail.ReadWrite in {_GMAIL}")], []),
    "scope_files_read": ({_GMAIL: "SCOPES = ['Files.Read.All']\n"}, [_e(f"the scope Files.Read.All in {_GMAIL}")], []),
    "scope_offline": ({_GMAIL: "SCOPES = ['offline_access']\n"}, [_e(f"the scope offline_access in {_GMAIL}")], []),
    "scope_graph": ({_GMAIL: "URL = 'https://graph.microsoft.com/v1.0/me'\n"},
                    [_e(f"the scope https://graph.microsoft.com/v1.0/me in {_GMAIL}")], [_host("graph.microsoft.com", _GMAIL)]),
    "scope_outlook": ({_GMAIL: "URL = 'https://outlook.office365.com/IMAP.AccessAsUser.All'\n"},
                      [_e(f"the scope https://outlook.office365.com/IMAP.AccessAsUser.All in {_GMAIL}")],
                      [_host("outlook.office365.com", _GMAIL)]),
    "scope_twice": ({_GMAIL: _SCOPE + "MORE = ['Mail.Send', 'Mail.Send']\n"},
                    [_e(f"{_READ}, the scope Mail.Send in {_GMAIL}")], []),
    # e by path: a file that says it without a line to read
    "auth_by_path": ({_AUTH: "x = 1\n"}, [_e(f"credential handling in {_AUTH}")], []),
    "auth_and_scope": ({_AUTH: _SCOPE}, [_e(f"credential handling in {_AUTH}"), _e(f"{_READ} in {_AUTH}")], []),
    "oauth_by_path": ({"connectors/providers/x/oauth_flow.py": "x = 1\n"},
                      [_e("credential handling in connectors/providers/x/oauth_flow.py")], []),
    "token_by_path": ({"connectors/adapters/gmail/src/token_store.py": "x = 1\n"},
                      [_e("credential handling in connectors/adapters/gmail/src/token_store.py")], []),
    "pbxproj_by_path": ({"hosts/ios/App.xcodeproj/project.pbxproj": "x\n"},
                        [_e("credential handling in hosts/ios/App.xcodeproj/project.pbxproj")], []),
    "entitlements_by_path": ({"hosts/ios/App.entitlements": "<plist/>\n", "hosts/ios/Dev.xcconfig": "X = 1\n"},
                             [_e("credential handling in hosts/ios/App.entitlements, hosts/ios/Dev.xcconfig")], []),
    "auth_outside_connectors": ({"src/loom/core/auth.py": "x = 1\n"}, [], []),
    "auth_test_lands": ({"connectors/adapters/gmail/tests/test_auth.py": "def test_auth():\n    pass\n"}, [], []),
    "scope_in_test": ({"connectors/adapters/gmail/tests/test_auth.py": "def test_scope():\n    assert 'googleapis.com/auth/'\n"}, [], []),
    "scope_in_tests_dir": ({"tests/test_scope.py": "X = 'googleapis.com/auth/'\n"}, [], []),
    "scope_in_the_check": ({"scripts/check.sh": "grep -E 'googleapis\\.com/auth/|CODE_SIGN_'\n"}, [], [_ref("scripts/check.sh")]),
    # f: an added outside host not already in the tree, in code that is no test, is a flag
    "host_new": ({_NETPY: _NET + 'OTHER = "https://api.newhost.io/v2/x"\n'}, [], [_host("api.newhost.io", _NETPY)]),
    "host_known": ({_NETPY: _NET + 'AGAIN = "https://api.known.org/v2"\n'}, [], []),
    "host_local": ({_NETPY: _NET + 'L = "http://localhost:8000/x"\n'}, [], []),
    "host_in_test": ({"tests/test_cases.py": _CASES + 'URL = "https://elsewhere.io/x"\n'}, [], []),
    "host_in_test_data": ({"tests/data.csv": "https://elsewhere.io/x\n"}, [], []),
    "scope_in_test_data": ({"tests/data.csv": "https://www.googleapis.com/auth/gmail.send\n"}, [], []),
    "host_in_prose": ({"docs/note.md": "See https://elsewhere.io/x for more.\n"}, [], []),
    "host_quoted_path": ({'src/loom/core/a"b.py': 'URL = "https://evil-host.io/x"\n'}, [], [_host("evil-host.io", 'src/loom/core/a"b.py')]),
    "host_tab_path": ({"src/loom/core/a\tb.py": 'URL = "https://evil-host.io/x"\n'}, [],
                      [_host("evil-host.io", "'src/loom/core/a\\tb.py'")]),
    "host_backslash_path": ({"src/loom/core/a\\b.py": 'URL = "https://evil-host.io/x"\n'}, [],
                            [_host("evil-host.io", "src/loom/core/a\\b.py")]),
    # f, whole hosts: a host that holds the letters of a known one is not that host (`ithub` is not `github`)
    "host_inside_a_known_one": ({_NETPY: _NET + 'X = "https://nown.org/x"\nY = "https://api.known.or/x"\n'}, [],
                                [_host("nown.org", _NETPY), _host("api.known.or", _NETPY)]),
    "host_a_suffix_of_a_known_one": ({_NETPY: _NET + 'X = "https://known.org/x"\n'}, [], [_host("known.org", _NETPY)]),
    "host_a_prefix_of_another": ({_NETPY: _NET + 'X = "https://api.known.org.evil.io/x"\n'}, [], [_host("api.known.org.evil.io", _NETPY)]),
    "host_inside_a_longer_one": ({_NETPY: _NET + 'X = "https://api.near.org/x"\n'}, [], [_host("api.near.org", _NETPY)]),
    "host_known_in_other_case": ({_NETPY: _NET + 'X = "https://docs.case-site.org/x"\n'}, [], []),
    "host_known_in_a_binary_file": ({_NETPY: _NET + 'X = "https://bin-site.org/x"\n'}, [], []),
    "host_known_exact": ({_NETPY: _NET + 'X = "https://www.googleapis.com/x"\n'}, [], []),
    "host_known_ends_a_sentence": ({_NETPY: _NET + 'X = "https://docs.known-site.org/x"\n'}, [], []),
    "host_scheme_case": ({_NETPY: _NET + 'X = "HTTPS://Evil-Host.io/x"\n'}, [], [_host("Evil-Host.io", _NETPY)]),
    "host_userinfo": ({_NETPY: _NET + 'X = "https://user:secret@evil-host.io/x"\n'}, [], [_host("evil-host.io", _NETPY)]),
    "host_userinfo_names_a_known_one": ({_NETPY: _NET + 'X = "https://api.known.org@evil-host.io/x"\n'}, [], [_host("evil-host.io", _NETPY)]),
    "host_ipv6_local": ({_NETPY: _NET + 'X = "http://[::1]:8000/x"\nY = "http://[::]:80/"\n'}, [], []),
    "host_ipv6": ({_NETPY: _NET + 'X = "http://[2001:db8::1]:8000/x"\n'}, [], [_host("[2001:db8::1]", _NETPY)]),
    "host_twice": ({_NETPY: _NET + 'X = "https://Evil-Host.io/x"\nY = "https://Evil-Host.io/y"\n',
                    "src/loom/core/other.py": 'X = "https://evil-host.io/z"\nY = "https://EVIL-HOST.io/z"\n'}, [],
                   [_host("Evil-Host.io", _NETPY)]),
    "host_bare": ({_NETPY: _NET + 'X = "evil-host.io:8000"\n'}, [], []),  # a named limit: only URLs are read
    "host_in_a_nul_file": ({"deploy/launchd/x.plist": '<string>https://nul-host.io/x</string>\n\0\n'}, [],
                           [_host("nul-host.io", "deploy/launchd/x.plist")]),
    "host_in_a_bad_byte_path": ({"src/loom/core/n\udcffet.py": 'URL = "https://bytes-host.io/x"\n'}, [],
                                [_host("bytes-host.io", "'src/loom/core/n\\udcffet.py'")]),
    # g: a destructive store change under storage/ or in a migration is a flag (storage is a sensitive path too)
    "store_delete": ({_DB: _STORE + 'CUT = "DELETE FROM rows WHERE x < ?"\n'}, [], [_drop("DELETE FROM", _DB), _sens(_DB)]),
    "store_drop_column": ({_DB: _STORE + 'CUT = "ALTER TABLE t DROP COLUMN c"\n'}, [], [_drop("ALTER TABLE t DROP", _DB), _sens(_DB)]),
    "store_alter_drop": ({_DB: _STORE + 'CUT = "ALTER TABLE t DROP c"\n'}, [], [_drop("ALTER TABLE t DROP", _DB), _sens(_DB)]),
    "store_case": ({"Src/Loom/Storage/db.py": 'CUT = "DELETE FROM rows"\n'}, [],
                   [_drop("DELETE FROM", "Src/Loom/Storage/db.py"), _sens("Src/Loom/Storage/db.py")]),
    "store_quoted_path": ({'src/loom/storage/a"b.py': 'CUT = "DELETE FROM rows"\n'}, [],
                          [_drop("DELETE FROM", 'src/loom/storage/a"b.py'), _sens('src/loom/storage/a"b.py')]),
    "store_backslash_path": ({"src/loom/storage/a\\b.py": 'CUT = "DELETE FROM rows"\n'}, [],
                             [_drop("DELETE FROM", "src/loom/storage/a\\b.py"), _sens("src/loom/storage/a\\b.py")]),
    "migration_drop": ({"src/loom/core/migrations.py": 'GO = "drop table old"\n'}, [], [_drop("drop table", "src/loom/core/migrations.py")]),
    # g, read across lines and comments
    "store_delete_split": ({_DB: _STORE + 'CUT = """DELETE\nFROM rows"""\n'}, [], [_drop("DELETE FROM", _DB), _sens(_DB)]),
    "store_drop_in_a_comment": ({_DB: _STORE + 'CUT = "DROP/**/TABLE rows"\n'}, [], [_drop("DROP TABLE", _DB), _sens(_DB)]),
    "store_in_a_comment": ({_DB: _STORE + 'CUT = "/* DELETE FROM rows */"\n'}, [], [_drop("DELETE FROM", _DB), _sens(_DB)]),
    "store_drop_spread": ({_DB: _STORE + 'CUT = """DROP\n  -- note\n  TABLE rows"""\n'}, [], [_drop("DROP TABLE", _DB), _sens(_DB)]),
    "store_alter_split": ({_DB: _STORE + 'CUT = """ALTER TABLE t\n  DROP COLUMN c"""\n'}, [], [_drop("ALTER TABLE t DROP", _DB), _sens(_DB)]),
    "store_truncate": ({_DB: _STORE + 'CUT = "TRUNCATE TABLE rows"\n'}, [], [_drop("TRUNCATE TABLE", _DB), _sens(_DB)]),
    "store_truncate_bare": ({_DB: _STORE + 'CUT = "truncate rows"\n'}, [], [_drop("truncate", _DB), _sens(_DB)]),
    "store_truncate_method": ({_DB: _STORE + "f.truncate()\n"}, [], [_sens(_DB)]),
    "store_additive": ({_DB: _STORE + 'ADD = "ALTER TABLE t ADD COLUMN c TEXT"\n'}, [], [_sens(_DB)]),
    "delete_elsewhere": ({_NETPY: _NET + 'CUT = "DELETE FROM rows"\n'}, [], []),
    # several at once: a sentence each, the holds in letter order
    "all_four": ({"src/loom/secrets/s.py": "x = 3\n", "tests/budget.py": _BUDGET.format(200.0, 100),
                  "pyproject.toml": _PYPROJECT.format('"pytest>=9"')},
                 [("b", "raises the tooling budget from 170 s to 200 s"),
                  _e("credential handling in src/loom/secrets/s.py")],
                 [_ref("tests/budget.py"), "changes dependencies in pyproject.toml: adds pytest>=9; removes pytest>=8"]),
    # a test case is removed or changed in any test file, a gate's or a product's: a flag; a case moved or renamed, its body
    # kept, is no change, and a new case is none
    "test_removed": ({"tests/test_cases.py": _CASES.replace("def test_drop():\n    pass\n\n\n", "")}, [],
                     [_lost("tests/test_cases.py", "test_drop")]),
    "row_removed": ({"tests/test_cases.py": _ROWS.format("[1, 3]")}, [], [_lost("tests/test_cases.py", "test_rows[2]")]),
    "test_changed": ({"tests/test_cases.py": _CASES.replace("def test_keep():\n    pass", "def test_keep():\n    assert 1")}, [],
                     [_lost("tests/test_cases.py", "test_keep")]),
    "file_removed": ({"tests/test_cases.py": None}, [],
                     [_lost("tests/test_cases.py", "test_drop", "test_keep", "test_rows", "test_rows[1]", "test_rows[2]", "test_rows[3]")]),
    "product_case_removed": ({"connectors/tool/tests/test_tool.py": _TOOL_CASE}, [],
                             [_lost("connectors/tool/tests/test_tool.py", "test_other")]),
    "assertion_loosened": ({"tests/test_moves.py": _MOVES.replace("assert 1 + 1 == 2", "assert 1 + 1")}, [],
                           [_lost("tests/test_moves.py", "test_one")]),
    "case_moved": ({"tests/test_moves.py": _TWO, "tests/test_target.py": _TARGET + "\n\n" + _ONE}, [], []),
    "case_moved_loosened": ({"tests/test_moves.py": _TWO, "tests/test_target.py": _TARGET + "\n\n" + _ONE.replace(" == 2", "")}, [],
                            [_lost("tests/test_moves.py", "test_one")]),
    "case_moved_to_a_new_file": ({"tests/test_moves.py": _TWO, "tests/test_fresh.py": _ONE}, [], []),
    # a skip is read in a new file too: cases moved into one that skips never run, and a new file that skips is a skip added
    "case_moved_to_a_skipped_file": ({"tests/test_moves.py": _TWO, "tests/test_fresh.py": "import pytest\n\npytestmark = pytest.mark.skip\n\n\n" + _ONE}, [],
                                     [_skip("tests/test_fresh.py", "pytestmark = pytest.mark.skip")]),
    "skip_in_a_new_file": ({"tests/test_fresh.py": _SKIPPED}, [], [_skip("tests/test_fresh.py", "pytestmark = pytest.mark.skip")]),
    # a case is moved only to a file pytest collects (`test_*.py` here): moved to `core_checks.py` it never runs, so it is lost
    "case_moved_out_of_reach": ({"tests/test_moves.py": _TWO, "tests/core_checks.py": _ONE}, [], [_lost("tests/test_moves.py", "test_one")]),
    "case_renamed": ({"tests/test_moves.py": _MOVES.replace("test_one", "test_uno")}, [], []),
    "case_moved_and_renamed": ({"tests/test_moves.py": _TWO, "tests/test_target.py": _TARGET + "\n\n" + _ONE.replace("test_one", "test_uno")}, [], []),
    "case_removed_for_another": ({"tests/test_moves.py": _ONE, "tests/test_target.py": _TARGET + "\n\ndef test_fresh():\n    assert 3\n"}, [],
                                 [_lost("tests/test_moves.py", "test_two")]),
    "case_new": ({"tests/test_moves.py": _MOVES + "\n\ndef test_three():\n    assert 3\n"}, [], []),
    "case_skipped": ({"tests/test_plain.py": "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    pass\n"}, [], [_lost("tests/test_plain.py", "test_a")]),
    "case_skipif": ({"tests/test_plain.py": "import pytest\n\n\n@pytest.mark.skipif(True, reason='x')\ndef test_a():\n    pass\n"}, [],
                    [_lost("tests/test_plain.py", "test_a")]),
    "class_skipped": ({"tests/test_klass.py": _KLASS.replace("class TestK", "@pytest.mark.skip\nclass TestK")}, [],
                      [_lost("tests/test_klass.py", "class TestK")]),
    "class_marked": ({"tests/test_klass.py": _KLASS.replace("    def test_k", "    pytestmark = pytest.mark.skip\n\n    def test_k")}, [],
                     [_lost("tests/test_klass.py", "class TestK")]),
    "module_skipped": ({"tests/test_plain.py": "import pytest\n\npytestmark = pytest.mark.skip\n\n\ndef test_a():\n    pass\n"}, [],
                       [_skip("tests/test_plain.py", "pytestmark = pytest.mark.skip")]),
    "module_skipif": ({"tests/test_plain.py": "import pytest\n\npytestmark = [pytest.mark.skipif(True, reason='x')]\n\n\ndef test_a():\n    pass\n"}, [],
                      [_skip("tests/test_plain.py", "pytestmark = [pytest.mark.skipif(True, reason='x')]")]),
    "module_xfail": ({"tests/test_plain.py": "import pytest\n\npytestmark = pytest.mark.xfail\n\n\ndef test_a():\n    pass\n"}, [],
                     [_skip("tests/test_plain.py", "pytestmark = pytest.mark.xfail")]),
    "importorskip": ({"tests/test_plain.py": "import pytest\n\nnp = pytest.importorskip('numpy')\n\n\ndef test_a():\n    pass\n"}, [],
                     [_skip("tests/test_plain.py", "np = pytest.importorskip('numpy')")]),
    "skip_the_module": ({"tests/test_plain.py": "import pytest\n\npytest.skip('no', allow_module_level=True)\n\n\ndef test_a():\n    pass\n"}, [],
                        [_skip("tests/test_plain.py", "pytest.skip('no', allow_module_level=True)")]),
    "method_changed": ({"tests/test_klass.py": _KLASS.replace("        pass", "        assert 1")}, [], [_lost("tests/test_klass.py", "test_k")]),
    "method_removed": ({"tests/test_klass.py": _KLASS.replace("    def test_k(self):\n        pass\n", "    pass\n")}, [],
                       [_lost("tests/test_klass.py", "test_k")]),
    "module_annotated": ({"tests/test_plain.py": "import pytest\n\npytestmark: list = [pytest.mark.skip]\n\n\ndef test_a():\n    pass\n"}, [],
                         [_skip("tests/test_plain.py", "pytestmark: list = [pytest.mark.skip]")]),
    # a case that never runs, though its def stays: not collected, shadowed, deleted or rebound; only the last binding counts
    "module_not_collected": ({"tests/test_plain.py": "__test__ = False\n\n\ndef test_a():\n    pass\n"}, [],
                             [_skip("tests/test_plain.py", "__test__ = False")]),
    "case_not_collected": ({"tests/test_plain.py": "def test_a():\n    pass\n\n\ntest_a.__test__ = False\n"}, [],
                           [_skip("tests/test_plain.py", "test_a.__test__ = False")]),
    "case_shadowed": ({"tests/test_plain.py": "def test_a():\n    pass\n\n\ndef test_a():\n    assert 1\n"}, [], [_lost("tests/test_plain.py", "test_a")]),
    "case_deleted": ({"tests/test_plain.py": "def test_a():\n    pass\n\n\ndel test_a\n"}, [], [_lost("tests/test_plain.py", "test_a")]),
    "case_rebound": ({"tests/test_plain.py": "import pytest\n\n\ndef test_a():\n    pass\n\n\ntest_a = pytest.mark.skip(test_a)\n"}, [],
                     [_lost("tests/test_plain.py", "test_a")]),
    "method_shadowed": ({"tests/test_klass.py": _KLASS + "\n    def test_k(self):\n        assert 1\n"}, [], [_lost("tests/test_klass.py", "test_k")]),
    "fixture_hollowed": ({"tests/test_helpers.py": _HELPERS.replace("return make_connection()", "return None")}, [],
                         [_lost("tests/test_helpers.py", "conn")]),
    "helper_hollowed": ({"tests/test_helpers.py": _HELPERS.replace("assert value == 1", "pass")}, [], [_lost("tests/test_helpers.py", "check")]),
    "helper_removed": ({"tests/test_helpers.py": _HELPERS.replace("def check(value):\n    assert value == 1\n\n\n", "").replace("check(1)", "pass")}, [],
                       [_lost("tests/test_helpers.py", "check", "test_uses")]),
    "helper_added": ({"tests/test_helpers.py": _HELPERS + "\n\ndef other():\n    return 1\n"}, [], []),
    "names_rebound": ({"tests/test_plain.py": "def test_a():\n    pass\n\n\nvalue = 1\nvalue = 2\ntest_a.mark = 1\n"}, [], []),
    "skip_stays": ({"tests/test_skipped.py": _SKIPPED + "\n\ndef test_b():\n    pass\n"}, [], []),
    "skip_removed": ({"tests/test_skipped.py": _SKIPPED.replace("pytestmark = pytest.mark.skip\n\n", "")}, [], []),
    "mark_made": ({"tests/test_plain.py": "import pytest\n\nslow = pytest.mark.skip(reason='x')\n\n\ndef test_a():\n    pass\n"}, [], []),
    "mark_aliased": ({"tests/test_plain.py": "import pytest\n\nlater = pytest.mark.skip\n\n\ndef test_a():\n    pass\n"}, [], []),
    "module_mark_lands": ({"tests/test_plain.py": "import pytest\n\npytestmark = pytest.mark.tooling\n\n\ndef test_a():\n    pass\n"}, [], []),
    "test_added": ({"tests/test_cases.py": _CASES + "\n\ndef test_new():\n    pass\n"}, [], []),
    "row_added": ({"tests/test_cases.py": _ROWS.format("[1, 2, 3, 4]")}, [], []),
    "rows_reordered": ({"tests/test_cases.py": _ROWS.format("[3, 2, 1]")}, [], []),
    # a removed ADR citation, wherever the code that carried it went
    "cite_removed": ({"src/loom/core/cite.py": "x = 1\n"}, [], ["removes the ADR citation ADR 0004 from src/loom/core/cite.py"]),
    "cite_reworded": ({"src/loom/core/cite.py": "# ADR 0004: ties break by insertion order, still\nx = 1\n"}, [], []),
    "cite_moved": ({"src/loom/core/cite.py": "x = 1\n", "src/loom/core/other.py": "# ADR 0004: ties break by insertion order\n"}, [], []),
    "cite_added": ({"src/loom/core/cite.py": "# ADR 0004: ties break by insertion order\n# ADR 0007 §2\nx = 1\n"}, [], []),
    "cite_file_deleted": ({"src/loom/core/cite.py": None}, [], ["removes the ADR citation ADR 0004 from src/loom/core/cite.py"]),
    # a sensitive path, named
    "sensitive_one": ({"src/loom/safety/k.py": "x = 1\n"}, [], [_sens("src/loom/safety/k.py")]),
    "sensitive_many": ({"src/loom/safety/k.py": "x = 1\n", "src/loom/audit/a.py": "x = 1\n", "src/loom/memory/m.py": "x = 1\n",
                        "connectors/providers/apple-fm/native/n.sh": "x\n"}, [],
                       ["touches the sensitive paths connectors/providers/apple-fm/native/n.sh, src/loom/audit/a.py, src/loom/memory/m.py and 1 more"]),
    "sensitive_storage": ({_DB: _STORE + "X = 1\n"}, [], [_sens(_DB)]),
    "sensitive_gmail": ({"connectors/adapters/gmail/src/loom_adapter_gmail/errors.py": "x = 1\n"}, [],
                        [_sens("connectors/adapters/gmail/src/loom_adapter_gmail/errors.py")]),
    "kit_lands": ({"connectors/adapters/kit/src/loom_tap_kit/checks.py": "x = 1\n"}, [], []),
    "gmail_other_lands": ({"connectors/adapters/gmail/src/loom_adapter_gmail/__init__.py": "x = 1\n"}, [], []),
}


def _fast_import(root: Path, heads: dict[str, tuple[str, dict[str, str | None]]]) -> None:
    """One branch per head off main, each a single commit, made by one `git fast-import` (a branch costs no process
    of its own, which is most of what a few dozen heads would take)."""
    def data(text: str) -> bytes:
        raw = text.encode()
        return b"data %d\n%s\n" % (len(raw), raw)
    stream = b""
    for name, (subject, files) in heads.items():
        stream += b"commit refs/heads/%s\ncommitter t <t@e.x> 1700000000 +0000\n" % name.encode() + data(subject)
        stream += b"from refs/heads/main\n"
        for path, text in files.items():  # a path may hold a byte that is no UTF-8: a lone surrogate stands for it
            raw = os.fsencode(path)
            stream += b"D %s\n" % raw if text is None else b"M 644 inline %s\n" % raw + data(text)
    subprocess.run(["git", "-C", str(root), "fast-import", "--quiet"], input=stream, check=True)


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("danger-repo")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.ignorecase", "false")  # a Mac's init says true, and then Design.md is folded onto DESIGN.md
    _write(root, _BASE)
    _git(root, "commit", "-q", "-m", "init(unit): the root, which is no churn")
    for i in range(3):  # three recent commits on a.py: the churn minimum
        _write(root, {"src/loom/core/a.py": f"x = {i + 1}\n"})
        _git(root, "commit", "-q", "-m", f"fix(unit): tweak {i}")
    heads = {**_HEADS, **{f"c_{n}": ("feat(unit): change", files) for n, (files, *_) in _CHANGES.items()}}
    _fast_import(root, heads)
    _git(root, "checkout", "-q", "main")
    return root


def _assess(repo, head, fit=_FIT, mutation=None):
    return danger.assess(repo, "main", head, "main", fit, mutation, _MANIFEST)


def test_prose_only_diff_carries_no_harm(repo):
    got = _assess(repo, "prose")
    assert (got["authority"], got["harm"], got["over"], got["executable"]) == ([], 0.0, False, False)
    assert "no executable file changed" in got["harm_line"]
    assert got["authority_line"].startswith("Authority: none")


def test_a_test_edit_has_the_noncode_rate(repo):
    """Harm does not see an edit to a test: a hollowed gate test carries the fit's rate for commits with
    no executable file, whatever it removed (the case reader, not harm, flags the gate tests)."""
    got = _assess(repo, "test_only", {**_FIT, "noncode": [10, 1]})
    assert (got["executable"], got["harm"], got["inputs"]) == (
        False, 0.1, {"contracts_or_config": 0, "churn": 0, "feature": 0, "mutation_unproven": 0})
    assert _assess(repo, "test_only", {**_FIT, "noncode": [10, 5]})["over"] is True, "the rate is all it has"


def test_contract_edit_is_harm_only(repo):
    """Contracts are a flag by their class, so danger.py reads no authority in them; their
    harm is the fitted `contracts_or_config` signal."""
    for head in ("contract_doc", "contract_code"):
        got = _assess(repo, head)
        assert got["authority"] == [] and got["inputs"]["contracts_or_config"] == 1, head
        assert got["over"] is False, "one signal alone stays under the line"
    assert _assess(repo, "contract_code", {**_FIT, "intercept": 0.0})["over"] is True


def test_two_signals_cross_the_line(repo):
    got = _assess(repo, "hot_feature")
    assert got["inputs"] == {"contracts_or_config": 0, "churn": 1, "feature": 1, "mutation_unproven": 0}
    assert got["harm"] == pytest.approx(0.5) and got["over"] is True and got["authority"] == []
    assert "churn=1 feature=1" in got["harm_line"] and "against a line of 40.0%" in got["harm_line"]
    one = _assess(repo, "hot_fix")
    assert one["inputs"]["feature"] == 0 and one["over"] is False and one["harm"] == 0.2689
    assert _assess(repo, "new_file")["inputs"]["churn"] == 0, "a file nobody touched lately is not hot"


def test_a_script_edit_is_harm_not_authority(repo):
    got = _assess(repo, "script")
    assert got["authority"] == [] and got["executable"] is True


def test_design_md_words_are_authority(repo):
    """Reason c: a changed word of DESIGN.md counts, a rewrap does not."""
    got = _assess(repo, "design_word")
    assert got["authority"] == ["changes the decision text of DESIGN.md"]
    assert got["authority_line"] == "Authority: present, the diff changes a decision: changes the decision text of DESIGN.md"
    assert _assess(repo, "design_rewrap")["authority"] == [], "a rewrap changes no word"


def test_the_mutation_result_raises_harm(repo):
    fit = {**_FIT, "weights": {**_FIT["weights"], "mutation_unproven": 2.0}}
    killed, survived = (_assess(repo, "hot_fix", fit, m) for m in ("killed", "survived"))
    assert (killed["over"], survived["over"]) == (False, True)
    assert survived["inputs"]["mutation_unproven"] == 1


def test_noncode_rate_over_the_line(repo):
    got = _assess(repo, "prose", {**_FIT, "noncode": [10, 5]})
    assert got["harm"] == 0.5 and got["over"] is True


def test_a_rename_reads_as_delete_and_add(repo):
    _git(repo, "checkout", "-q", "-b", "renamed", "main")
    _git(repo, "mv", "DESIGN.md", "DESIGN2.md")
    _git(repo, "commit", "-q", "-m", "docs(unit): move")
    _git(repo, "checkout", "-q", "main")
    assert sorted(s for s, _ in danger.changes(repo, "main", "renamed")) == ["A", "D"]
    assert len(_assess(repo, "renamed")["authority"]) == 1, "the retired DESIGN.md lost every word"


# --- the command line ------------------------------------------------------------------------------------------


# --- the command line ------------------------------------------------------------------------------------------


def test_outcome_prints_one_fact_per_line(repo, tmp_path, capsys):
    fit = tmp_path / "fit.json"
    fit.write_text(json.dumps(_FIT))
    assert danger.main(["outcome", "--repo", str(repo), "--base", "main", "--head", "c_all_four", "--fit", str(fit),
                        "--mutation", "killed"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert [line.split("\t")[0] for line in out] == ["harm", "authority", "hold", "hold", "flag", "flag"]
    assert out[0].startswith("harm\tHarm estimate: ") and out[1] == "authority\tAuthority: none (no decision text changed)"
    assert out[2] == "hold\tb\traises the tooling budget from 170 s to 200 s"
    assert out[3] == "hold\te\tgives Loom new access: credential handling in src/loom/secrets/s.py"
    assert out[4] == "flag\tchanges referee code in tests/budget.py" and out[5].startswith("flag\tchanges dependencies in pyproject.toml")


def test_the_command_line_reads_both(repo, tmp_path, capsys):
    fit = tmp_path / "fit.json"
    fit.write_text(json.dumps(_FIT))
    assert danger.main(["outcome", "--repo", str(repo), "--base", "main", "--head", "hot_feature", "--fit", str(fit),
                        "--mutation", "killed"]) == 0
    harm, authority, flag = capsys.readouterr().out.splitlines()
    assert harm.startswith("harm\tHarm estimate: 50.0% against a line of 40.0%") and authority.startswith("authority\tAuthority: none")
    assert flag == "flag\tits estimated harm is 50.0%, over the line of 40.0%"
    assert danger.main(["outcome", "--repo", str(repo), "--base", "main", "--head", "design_word", "--fit", str(fit),
                        "--history", "main", "--subject", "docs(unit): words"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == "authority\tAuthority: present, the diff changes a decision: changes the decision text of DESIGN.md"
    assert lines[2] == "hold\tc\tchanges the decision text of DESIGN.md"


def test_outcome_fails_closed(repo, tmp_path, capsys):
    argv = ["outcome", "--repo", str(repo), "--base", "main", "--head", "prose"]
    assert danger.main([*argv, "--fit", str(tmp_path / "missing.json")]) == 2
    assert "reviewed frozen fit" in capsys.readouterr().err
    fit = tmp_path / "fit.json"
    fit.write_text(json.dumps(_FIT))
    assert danger.main(["outcome", "--repo", str(repo), "--base", "nope", "--head", "prose", "--fit", str(fit)]) == 2
    assert "danger: git diff" in capsys.readouterr().err


def test_a_newline_breaks_no_line(repo, monkeypatch):
    """The output is one fact per line, tab-separated, whatever a path holds: the door reads it by those lines."""
    monkeypatch.setattr(danger, "changes", lambda *_: [("A", "docs/protocols/new\nfile.md"), ("A", "src/loom/safety/new\tfile.py")])
    monkeypatch.setattr(danger, "added_lines", lambda *_: [])
    monkeypatch.setattr(danger, "_sides", lambda *_: ("", "x = 1\n"))
    out = danger.render_outcome(danger.landing(repo, "main", "new_file", "main", {**_FIT, "history": False},
                                               manifest=_MANIFEST, subject="fix(unit): add")).splitlines()
    assert [line.split("\t")[0] for line in out] == ["harm", "authority", "hold", "flag"]
    assert out[2] == "hold\tb\tchanges how we work in 'docs/protocols/new\\nfile.md'"
    assert out[3] == "flag\ttouches the sensitive paths 'src/loom/safety/new\\tfile.py'"


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE source(id INTEGER PRIMARY KEY, role TEXT);
            INSERT INTO source VALUES (1, 'archive'), (2, 'current');
            CREATE TABLE git_commit(source_id INTEGER, sha TEXT, committed_at TEXT, parent_count INTEGER);
            CREATE TABLE commit_file(source_id INTEGER, sha TEXT, path TEXT);
        """)
    monkeypatch.setenv("LOOM_CODE_INDEX_DB", str(path))
    return path


def _archive(db, commits):
    with sqlite3.connect(db) as conn:
        for sha, timestamp, parents, paths in commits:
            conn.execute("INSERT INTO git_commit VALUES (1, ?, ?, ?)", (sha, timestamp, parents))
            conn.executemany("INSERT INTO commit_file VALUES (1, ?, ?)", [(sha, p) for p in paths])


def test_archive_churn_survives_genesis(repo, database):
    path = "src/loom/core/new.py"
    _archive(database, [(f"archived-{i}", f"2020-01-0{i+1}T00:00:00Z", 1, [path]) for i in range(3)])
    root = _git(repo, "rev-list", "--max-parents=0", "main")
    window = danger.recent_sets(repo, root, 10, _MANIFEST)
    assert danger.features(_MANIFEST, [path], True, window, None, _FIT["churn"])[0]["churn"] == 1
    assert _assess(repo, "new_file")["inputs"]["churn"] == 1


def test_churn_deduplicates_and_skips_roots(repo, database):
    shas = _git(repo, "rev-list", "main").splitlines()
    path = "src/loom/core/a.py"
    _archive(database, [(sha, "2020-01-01T00:00:00Z", 1, [path]) for sha in shas])
    _archive(database, [("archive-root", "2020-01-01T00:00:00Z", 0, [path]),
                        ("archive-merge", "2020-01-01T00:00:00Z", 2, [path])])
    assert danger.recent_sets(repo, "main", 10, _MANIFEST) == [{path}] * 3


def test_churn_window_joins_both_sources(repo, database):
    path = "src/loom/core/new.py"
    _archive(database, [(f"archive-{i}", f"2020-01-0{i+1}T00:00:00Z", 1, [path]) for i in range(3)])
    window = danger.recent_sets(repo, "main", 4, _MANIFEST)
    assert len(window) == 4 and sum(path in paths for paths in window) == 1


@pytest.mark.parametrize("contents", [None, "not sqlite", "empty"])
def test_missing_history_refuses_the_outcome(repo, tmp_path, monkeypatch, capsys, contents):
    path = tmp_path / "bad.db"
    if contents == "empty":
        sqlite3.connect(path).close()
    elif contents:
        path.write_text(contents)
    monkeypatch.setenv("LOOM_CODE_INDEX_DB", str(path))
    fit = tmp_path / "fit.json"
    fit.write_text(json.dumps(_FIT))
    assert danger.main(["outcome", "--repo", str(repo), "--base", "main", "--head", "hot_fix", "--fit", str(fit)]) == 2
    captured = capsys.readouterr()
    assert "code-index database" in captured.err and captured.out == ""
    assert path.exists() is (contents is not None), "a missing DB must never be created"


def test_genesis_disables_only_harm(repo, monkeypatch):
    monkeypatch.setenv("LOOM_CODE_INDEX_DB", "/no-such-history/index.db")
    got = _assess(repo, "design_word", {**_FIT, "history": False})
    assert got["harm"] is None and got["over"] is False and got["authority"]
    assert "Harm estimate: not computed (history=false; the holds and flags alone decide" in got["harm_line"]
    assert danger.landing(repo, "main", "hot_feature", "main", {**_FIT, "history": False}, manifest=_MANIFEST)["flags"] == []


def _branch(repo, name, files, subject="feat(unit): change", moves=()):
    """A branch off main with `files` written and each (from, to) of `moves` git-mv'd, as one commit."""
    _git(repo, "checkout", "-q", "-b", name, "main")
    for src, dst in moves:
        (repo / dst).parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", src, dst)
    _write(repo, files)
    _git(repo, "commit", "-q", "-m", subject)
    _git(repo, "checkout", "-q", "main")


def _hidden(repo, head, subject):
    return _landing(repo, head, subject=subject)["refused"]


@pytest.mark.parametrize("head, subject, refused", [
    ("new_file", "feat(unit): add a file", False), ("new_file", "fix(unit): add a file", False),
    ("new_file", "refactor(unit): split a file", False), ("new_file", "docs(unit): add a file", True),
    ("new_file", "test(unit): add a file", True), ("new_file", "chore(unit): add a file", True),
    ("new_file", "documentation(unit): add a file", True),  # a type nobody listed is not one that may carry code
    ("hidden_new", "docs(unit): add notes", True),  # src/loom/core/tests/ holds source: only the test kind is a test
    ("hidden_def", "test(unit): add a test", True),
    ("hot_fix", "docs(unit): reword", True),  # an edit of code, with no new definition, is code all the same
    ("hot_fix", "chore(unit): tidy", True), ("hot_fix", "test(unit): tidy", True), ("script", "chore(unit): cap", True),
    ("hot_fix", "fix(unit): reword", False),
    ("new_doc", "docs(unit): add notes", False), ("new_doc", "chore(unit): add notes", False),
    ("new_doc", "test(unit): add notes", True),  # prose is no test
    ("real_tests", "test(unit): cover", False), ("real_tests", "chore(unit): cover", False),
    ("real_tests", "docs(unit): cover", True),  # a test is no prose
    ("test_only", "test(unit): hollow", False), ("test_only", "docs(unit): hollow", True),
    ("prose", "docs(unit): note", False), ("prose", "chore(unit): note", False), ("prose", "test(unit): note", True),
    ("lock_only", "chore(unit): lock", False), ("lock_only", "docs(unit): lock", True),  # a lockfile is generated, no prose
    ("lock_only", "test(unit): lock", True),
], ids=lambda v: v if isinstance(v, str) else None)
def test_a_type_cannot_hide_code(repo, head, subject, refused):
    """The type is what the PR's reader sees: docs touches prose only, test touches tests and their data only, any
    other type that may not carry code (chore, a type nobody listed) touches no code, by the kinds of kinds.toml."""
    got = _hidden(repo, head, subject)
    assert (got is not None) is refused, got
    if got:
        assert got.startswith(f"the header says {subject.split('(')[0]}, but the diff touches ")
        assert "a diff that touches code is one of feat, fix, refactor" in got


def test_a_refusal_names_the_paths(repo):
    assert _hidden(repo, "new_file", "docs(unit): add a file") == (
        "the header says docs, but the diff touches src/loom/core/new.py; docs may touch only prose, and a diff that "
        "touches code is one of feat, fix, refactor, perf, build, revert, init")
    assert _hidden(repo, "hot_fix", "test(unit): tidy").startswith(
        "the header says test, but the diff touches src/loom/core/a.py; test may touch only a test or its data, and")
    assert _hidden(repo, "script", "chore(unit): cap").startswith(
        "the header says chore, but the diff touches scripts/a-tool.sh; chore may touch only prose, a test or a generated file, and")
    mixed = _hidden(repo, "real_tests", "docs(unit): cover")
    assert "connectors/tool/tests/test_new.py, tests/test_added.py and 1 more" in mixed, mixed


def test_a_rename_touches_what_it_changes(repo):
    """A rename-only diff touches nothing; a rename that also changes the file touches both paths; a move from one
    role to another touches both."""
    _branch(repo, "renamed_only", {}, moves=[("src/loom/core/big.py", "src/loom/core/b.py")])
    grown = "".join(f"VALUE_{i} = {i}\n" for i in range(20)) + "\n\ndef added():\n    return 1\n"
    _branch(repo, "renamed_and_grown", {"src/loom/core/b.py": grown}, moves=[("src/loom/core/big.py", "src/loom/core/b.py")])
    _branch(repo, "code_into_prose", {}, moves=[("src/loom/core/big.py", "docs/big.md")])
    assert _hidden(repo, "renamed_only", "refactor(unit): move") is None
    assert _hidden(repo, "renamed_only", "chore(unit): move") is None
    assert _hidden(repo, "renamed_only", "docs(unit): move") is None
    assert "src/loom/core/b.py, src/loom/core/big.py;" in _hidden(repo, "renamed_and_grown", "chore(unit): move")
    assert _hidden(repo, "renamed_and_grown", "refactor(unit): move") is None
    assert "src/loom/core/big.py;" in _hidden(repo, "code_into_prose", "docs(unit): move")
    assert danger.added_code(repo, "main", "renamed_only", _MANIFEST) == []
    assert danger.added_code(repo, "main", "renamed_and_grown", _MANIFEST) == ["src/loom/core/b.py: new definitions added"]


def test_docs_and_generated_touch_no_code(repo):
    block = "# Notes\n\n```python\ndef example():\n    return 1\n```\n"
    _branch(repo, "docs_and_generated", {"docs/note.md": block, "docs/schema.md": "# Schema\n", "tests/bundles/a.yaml": "a: 1\n",
                                          "uv.lock": _GATES["uv.lock"].replace("8.0", "9.0")}, subject="chore(unit): notes")
    assert _hidden(repo, "docs_and_generated", "chore(unit): notes") is None
    assert danger.added_code(repo, "main", "docs_and_generated", _MANIFEST) == [], "a doc full of code blocks adds none"
    got = _hidden(repo, "docs_and_generated", "docs(unit): notes")
    assert "docs/schema.md, tests/bundles/a.yaml and 1 more" in got, "generated files and test data are no prose"


def test_the_header_does_not_lower_harm(repo):
    """Harm's `feature` signal is a new file or a top-level definition in the diff: a feature spelled `fix(` reads the
    same, and a fix spelled `feat(` reads as the fix it is."""
    fit = {**_FIT, "history": True}
    for head, subject, feature in (("hot_feature", "feat(unit): more", 1), ("hot_feature", "fix(unit): more", 1),
                                   ("hot_fix", "feat(unit): more", 0), ("hot_fix", "fix(unit): more", 0)):
        got = danger.landing(repo, "main", head, "main", fit, manifest=_MANIFEST, subject=subject)
        assert got["inputs"]["feature"] == feature and got["over"] is bool(feature), (head, subject)
    assert danger.landing(repo, "main", "hot_feature_as_fix", "main", fit, manifest=_MANIFEST)["over"] is True


def test_the_refusal_reaches_the_door(repo, tmp_path, capsys):
    fit = tmp_path / "fit.json"
    fit.write_text(json.dumps({**_FIT, "history": False}))
    assert danger.main(["outcome", "--repo", str(repo), "--base", "main", "--head", "new_file", "--fit", str(fit),
                        "--subject", "chore(#7): add a file"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "refuse\tthe header says chore, but the diff touches src/loom/core/new.py; chore may touch only prose, a test or a "
        "generated file, and a diff that touches code is one of feat, fix, refactor, perf, build, revert, init")
    assert danger.main(["outcome", "--repo", str(repo), "--base", "main", "--head", "new_file", "--fit", str(fit),
                        "--subject", "feat(#7): add a file"]) == 0
    assert "refuse" not in capsys.readouterr().out


def test_no_test_kind_refuses():
    bare = dataclasses.replace(_MANIFEST, kinds=tuple(k for k in _MANIFEST.kinds if k.name != "test"))
    with pytest.raises(kinds.ManifestError, match="no `test` kind"):
        danger.is_test(bare, "tests/test_a.py")


@pytest.mark.parametrize("value", [None, 1, "false"])
def test_history_flag_must_be_boolean(tmp_path, value):
    path = tmp_path / "fit.json"
    path.write_text(json.dumps({**_FIT, "history": value}))
    with pytest.raises(danger.FitError, match="invalid frozen fit"):
        danger.load_fit(path)


@pytest.mark.parametrize("path", ["src/loom/core/café.py", "src/loom/core/tab\there.py"])
def test_git_churn_preserves_path_names(tmp_path, path):
    repo = tmp_path / "unusual-paths"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, {"README.md": "root\n"})
    _git(repo, "commit", "-q", "-m", "init(unit): root")
    for i in range(3):
        _write(repo, {path: f"VALUE = {i}\n"})
        _git(repo, "commit", "-q", "-m", "feat(unit): edit")
    assert danger.recent_sets(repo, "main", 10, _MANIFEST) == [{path}] * 3


def test_churn_keeps_log_order_for_ties(repo, monkeypatch):
    raw = "".join(f"\x01{sha}\x021000\x02parent\0\n{path}\0" for sha, path in
                  (("a", "src/newest.py"), ("z", "src/older.py")))
    monkeypatch.setattr(danger, "git", lambda *_: raw)
    assert danger.recent_sets(repo, "main", 1, _MANIFEST) == [{"src/newest.py"}]


# --- the holds and the flags (what the PR doors read: `danger.py outcome`) --------------------------------------


def _landing(repo, head, fit=None, subject=None):
    """The landing of a head; without a fit, harm is not computed (history=false), which the holds do not need."""
    fit = fit or {**_FIT, "history": False}
    return danger.landing(repo, "main", head, "main", fit, manifest=_MANIFEST, subject=subject)


@pytest.mark.parametrize("name", list(_CHANGES))
def test_every_head_has_its_verdict(repo, name):
    """The verdict of every head, whole: its holds in letter order, its flags in the order of the reasons. Every
    refusal has its neighbour that lands (a lookalike path, a known host, a test, an added column, a moved case)."""
    _, holds, flags = _CHANGES[name]
    got = _landing(repo, f"c_{name}")
    assert (got["holds"], got["flags"]) == (holds, flags)


# --- the rules of the split, one test each (a mutation of the rule fails it) ----------------------------------------

_ASKS = {"decision text": ("adr_word", "c", "changes the decision text of ADR 0001"),
         "how we work in prose": ("protocol", "b", "changes how we work in docs/protocols/p.md"),
         "a cap raised": ("max_words_raised", "b", "raises the most words in a goal issue from 400 to 500"),
         "new access": ("scope_added", "e", f"gives Loom new access: {_READ} in {_GMAIL}")}
_CALLS = ("schema", "script", "hook", "kinds_glob_added", "dep_added", "lock_git_added", "host_new", "store_delete", "sensitive_one",
          "gate_case_removed", "test_removed", "assertion_loosened", "case_skipped", "module_skipped", "cite_removed", "class_narrowed")


@pytest.mark.parametrize(("question", "head", "letter", "sentence"), [(q, *v) for q, v in _ASKS.items()], ids=list(_ASKS))
def test_a_hold_is_a_decision_question(repo, question, head, letter, sentence):
    """Rule 1: the four things the maintainer answers, each one plain sentence (the door says it as 'it <sentence>')."""
    assert _landing(repo, f"c_{head}")["holds"] == [(letter, sentence)]


@pytest.mark.parametrize(("path", "head"), [
    ("connectors/adapters/CHARTER.md", "charter_word"), ("connectors/providers/CHARTER.md", "charter_providers_word"),
    ("connectors/CLAUDE.md", "connectors_claude_word"),
])
def test_a_charter_is_decision_text(repo, path, head):
    """A charter, like the connectors' CLAUDE.md, is architecture: a changed word asks the maintainer (c) as an ADR's does,
    and calls no review (the path was once `sensitive`, a flag); a rewrap or a member's own file changes nothing."""
    assert danger.touches(path) == ["decision text"]
    got = _landing(repo, f"c_{head}")
    assert (got["holds"], got["flags"]) == ([_c(path)], [])
    assert _landing(repo, "c_charter_rewrap")["holds"] == [] and _landing(repo, "c_member_charter_lands")["holds"] == []


@pytest.mark.parametrize("head", _CALLS)
def test_nothing_else_is_a_hold(repo, head):
    """Rule 1, the other side: a schema, a dependency, an outside host, a destructive store change, a sensitive path,
    referee code, a test case changed, a gate taken out of a class: each calls a review and asks nothing."""
    got = _landing(repo, f"c_{head}")
    assert got["holds"] == [] and got["flags"], head


@pytest.mark.parametrize(("head", "reasons"), [
    ("schema", 1), ("script", 1), ("hook", 1), ("agent_not_prose", 1), ("kinds_glob_added", 1), ("conftest_root", 1),
    ("dep_added", 1), ("store_delete", 2), ("host_new", 1), ("sensitive_one", 1), ("assertion_loosened", 1),
    ("product_case_removed", 1), ("gate_case_removed", 2), ("cite_removed", 1), ("max_words_raised", 1),
])
def test_a_review_trigger_is_a_flag(repo, head, reasons):
    """Rule 2: each trigger of the review is a flag, and only a flag (a cap raised is both a hold and referee code)."""
    assert len(_landing(repo, f"c_{head}")["flags"]) == reasons


@pytest.mark.parametrize("path", [
    "docs/protocols/module-routine.md", "docs/protocols/x/y.md", "CLAUDE.md", ".claude/agents/loom-judge.md", "Docs/Protocols/x.md", "claude.md",
])
def test_prose_is_no_referee_code(path):
    assert danger.work_paths([path]) == ([path], [])


@pytest.mark.parametrize("path", [
    "scripts/pr_land.py", ".githooks/pre-commit", ".claude/settings.json", ".claude/hooks/h.sh", ".claude/agents/a.json", ".mcp.json",
    ".github/CODEOWNERS", "kinds.toml", "tests/budget.py", "tests/doors.py", "tests/test_pr_doors.py", "conftest.py", "pytest.ini",
])
def test_the_rest_is_referee_code(path):
    assert danger.work_paths([path]) == ([], [path])


@pytest.mark.parametrize("path", ["src/loom/core/a.py", "docs/modules/api.md", "README.md", "connectors/CLAUDE.md", "DESIGN.md", "tests/test_core_loop.py"])
def test_other_paths_are_neither(path):
    assert danger.work_paths([path]) == ([], [])


def test_the_prose_is_a_part_of_how_we_work():
    """Every pattern of PROSE names a path the class holds, so no prose path is outside the class."""
    for pattern in danger.PROSE:
        path = pattern.replace("*", "probe") + ("probe.md" if pattern.endswith("/") else "")
        assert "how we work" in danger.touches(path) and danger.work_paths([path]) == ([path], []), pattern


@pytest.mark.parametrize(("name", "changed"), [
    ("case_moved", False), ("case_moved_to_a_new_file", False), ("case_renamed", False), ("case_moved_and_renamed", False),
    ("case_moved_to_a_skipped_file", False), ("case_moved_out_of_reach", True),
    ("gate_case_moved", False), ("case_new", False), ("test_added", False), ("assertion_loosened", True), ("case_moved_loosened", True),
    ("product_case_removed", True), ("case_removed_for_another", True), ("gate_case_changed", True), ("test_removed", True),
])
def test_a_moved_case_is_no_change(repo, name, changed):
    """Rule 3: a case moved to another file, or renamed, with its body kept is no change; a new case is never a trigger;
    a case whose body differs, or whose name is gone with no identical body elsewhere, is."""
    flags = _landing(repo, f"c_{name}")["flags"]
    assert any(f.startswith("removes or changes the test cases") for f in flags) is changed, flags


def test_the_hold_letters_stay(repo):
    """Rule 4: b, c and e keep their letters (a, d, f and g are retired, and never reused); b also holds a gate's cap."""
    assert danger.LETTERS == {"how we work": "b", "decision text": "c", "credentials": "e"}
    assert {letter for _, holds, _ in _CHANGES.values() for letter, _ in holds} == {"b", "c", "e"}
    for name, cls in (("protocol", "how we work"), ("budget_raised", "how we work"), ("adr_word", "decision text"), ("secrets", "credentials")):
        assert {letter for letter, _ in _landing(repo, f"c_{name}")["holds"]} == {danger.LETTERS[cls]}, name


def test_harm_is_as_before_its_line_flags(repo):
    """Rule 5: the fit is the frozen one and harm is the same number; over its line a change is reviewed, never held."""
    fit = danger.load_fit(Path(danger.__file__).with_name("danger-fit.json"))
    assert danger.probability(fit, dict.fromkeys(danger.FEATURES, 0)) == pytest.approx(0.0836, abs=1e-4)
    assert danger.probability(fit, {**dict.fromkeys(danger.FEATURES, 0), "contracts_or_config": 1}) == pytest.approx(0.2796, abs=1e-4)
    under = _landing(repo, "contract_code", _FIT)
    assert under["harm"] == 0.3775 and under["flags"] == ["changes the schema in src/loom/contracts/m.py"]
    over = _landing(repo, "contract_code", {**_FIT, "intercept": 0.0})
    assert over["harm"] == 0.8176 and over["holds"] == []
    assert over["flags"] == ["its estimated harm is 81.8%, over the line of 40.0%", "changes the schema in src/loom/contracts/m.py"]


def test_harm_flags_and_does_not_hold(repo):
    got = _landing(repo, "hot_feature", _FIT)
    assert got["flags"] == ["its estimated harm is 50.0%, over the line of 40.0%"] and got["holds"] == []
    assert _landing(repo, "hot_fix", _FIT)["flags"] == [], "within the line, nothing"


def test_a_symlink_into_scripts_is_referee(repo):
    _git(repo, "checkout", "-q", "-b", "linked", "main")
    (repo / "scripts" / "link.sh").symlink_to("../README.md")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feat(unit): link")
    _git(repo, "checkout", "-q", "main")
    got = _landing(repo, "linked")
    assert (got["holds"], got["flags"]) == ([], [_ref("scripts/link.sh")])


def test_a_rename_out_is_still_referee(repo):
    _git(repo, "checkout", "-q", "-b", "moved", "main")
    _git(repo, "mv", "scripts/a-tool.sh", "src/loom/core/a-tool.sh")
    _git(repo, "commit", "-q", "-m", "feat(unit): move")
    _git(repo, "checkout", "-q", "main")
    got = _landing(repo, "moved")
    assert (got["holds"], got["flags"]) == ([], [_ref("scripts/a-tool.sh")])


def test_no_false_credential_hold(repo):
    """The patterns of the credential check live in how we work: a diff that adds them there, or to a test, is
    reviewed for that and asks no question about a scope. A scope anywhere else is new access."""
    for name in ("scope_in_the_check", "scope_in_test", "scope_in_tests_dir"):
        assert not [h for h in _landing(repo, f"c_{name}")["holds"] if h[0] == "e"], name
    assert [h[0] for h in _landing(repo, "c_scope_added")["holds"]] == ["e"]


def test_every_cap_is_still_set():
    """The reader of the caps finds them by name: a renamed constant would drop out of the specifics unseen. Each
    table is read in full: a file in both (scripts/pr_land.py, scripts/tracker.py) is held to its names in each, so
    one table cannot shadow the other. tests/test_tooling_map.py keeps each file read here mapped to this test."""
    for table_name, table in (("CAPS", danger.CAPS), ("MINS", danger.MINS)):
        for path, names in table.items():
            if path == "kinds.toml":
                continue
            found = danger._numbers(path, (_ROOT / path).read_text(), names)
            assert [n for n in names if n not in found] == [], f"{table_name}: {path}"


def test_the_specifics_read_the_real_table():
    """The classes table the specifics compare is this script's own, with its PROSE: the literal is readable as it stands."""
    assert danger._classes_in((_ROOT / "scripts/danger.py").read_text()) == {
        **{k: tuple(v) for k, v in danger.CLASSES.items()}, "how we work prose": danger.PROSE}


def test_every_number_has_plain_words():
    """Every cap, every minimum and every number of kinds.toml reads as plain words in a hold, so the maintainer answers it
    yes or no: none lacks its words, no two share them, and no sentence names a constant or a kind outside a parenthesis."""
    sentences = []
    for table in (danger.CAPS, danger.MINS):
        for path, words in table.items():
            found = danger._numbers(path, (_ROOT / path).read_text(), words)
            assert [label for label in found if label not in words and " " not in label] == [], f"no words for a number of {path}"
            for label in {*found, *words}:
                sentences += [danger._moved(words.get(label, label), 1, 2, "raises"), danger._moved(words.get(label, label), 1, None, "raises")]
    assert len(sentences) > 100, "the tables are empty or moved: this would pass vacuously"
    assert len(set(sentences)) == len(sentences), "two numbers share their words"
    for sentence in sentences:
        assert not re.search(r"_|\bkind\.|\bmemory\.|\[", re.sub(r"\([^)]*\)", "", sentence)), sentence


def test_a_kind_reads_by_its_own_unit():
    """`kind.adr.per_file` is the word limit of one ADR; the unit is the kind's own, and a kind not named says `<name> file`."""
    text = ('[kind.adr]\nper_file = 598\ntotal = 6075\n[kind.tool]\nunit = "lines"\nper_file = 949\ndocstring_lines = 15\n'
            '[kind.test]\ntest_name_max = 40\n[kind.odd-one]\nunit = "bytes"\ntotal = 7\n[memory]\nindex_max_lines = 30\n[other]\nn = 1\n')
    assert danger._numbers("kinds.toml", text, ()) == {
        "the word limit of one ADR": 598, "the word limit of all ADRs together": 6075, "the line limit of one script or hook file": 949,
        "the most lines in the module docstring of one script or hook file": 15, "the most characters in a test's name": 40,
        "the byte limit of all odd-one files together": 7, "memory.index_max_lines": 30, "other.n": 1}
    assert danger._moved("the word limit of one ADR", 598, 700, "raises") == "raises the word limit of one ADR from 598 to 700"
    assert danger._moved("the tooling budget| s", 170, 200, "raises") == "raises the tooling budget from 170 s to 200 s"


def test_work_paths_takes_manifests_beyond():
    """Referee code is the class's, and the manifests that change beyond their dependencies, if the change has them."""
    assert danger.work_paths(["pyproject.toml", "src/a.py"]) == ([], [])
    assert danger.work_paths(["pyproject.toml", "src/a.py"], ["pyproject.toml"]) == ([], ["pyproject.toml"])
    assert danger.work_paths(["src/a.py"], ["pyproject.toml"]) == ([], []), "only a path of the change"
    assert danger.work_paths(["CLAUDE.md", "scripts/x.py"], ["pyproject.toml"]) == (["CLAUDE.md"], ["scripts/x.py"])


@pytest.mark.parametrize(("name", "beyond"), [
    ("dep_added", []), ("dep_removed", []), ("manifest_comment", []), ("group_added", []), ("lock_repinned", []), ("lock_requires_python", []),
    ("manifest_lookalike", []), ("manifest_other_entry", ["pyproject.toml"]), ("manifest_dep_and_other", ["pyproject.toml"]),
    ("manifest_unreadable", ["pyproject.toml"]), ("member_manifest", ["connectors/adapters/gmail/pyproject.toml"]),
    ("manifest_case", ["Sub/PyProject.toml"]),
])
def test_only_a_manifest_beyond_is_work(repo, name, beyond):
    """A pyproject.toml is how we work (a gate path, pytest's config sits there) when, and only when, a table that is no
    dependency entry changes, or it does not parse; a lockfile, a lookalike name or a changed dependency is not."""
    assert danger.manifests_beyond(repo, "main", f"c_{name}") == beyond


_PYTEST_TOML = '[project]\nname = "x"\n[tool.pytest.ini_options]\n{}\n'
_CHECKS = _PYTEST_TOML.format('python_files = "check_*.py"')


def _tiny(tmp_path: Path, base: dict[str, str], head: dict[str, str | None]) -> Path:
    """A throwaway repo: `base` is main, `head` the one commit of the branch `head`."""
    root = tmp_path / "tiny"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.ignorecase", "false")
    _write(root, base)
    _git(root, "commit", "-q", "-m", "init(unit): root")
    _git(root, "checkout", "-q", "-b", "head")
    _write(root, head)
    _git(root, "commit", "-q", "-m", "feat(unit): change")
    return root


@pytest.mark.parametrize(("files", "patterns"), [
    ({}, ["test_*.py"]), ({"pyproject.toml": '[project]\nname = "x"\n'}, ["test_*.py"]),
    ({"pyproject.toml": _PYTEST_TOML.format('addopts = "-q"')}, ["test_*.py"]),
    ({"pyproject.toml": _PYTEST_TOML.format('python_files = "check_*.py spec_*.py"')}, ["check_*.py", "spec_*.py"]),
    ({"pyproject.toml": _PYTEST_TOML.format('python_files = ["check_*.py"]')}, ["check_*.py"]),
    ({"pytest.ini": "[pytest]\npython_files = check_*.py\n"}, []), ({"tox.ini": "[pytest]\n"}, []), ({"setup.cfg": "[tool:pytest]\n"}, []),
    ({"pyproject.toml": _CHECKS, "pytest.ini": "[pytest]\n"}, []), ({"pyproject.toml": "[tool\n"}, []),
], ids=lambda v: repr(v)[:40])
def test_main_config_says_what_is_collected(tmp_path, files, patterns):
    """The file name patterns pytest collects as main configures it: `python_files` of its pyproject.toml, else `test_*.py`; a
    pytest config in a file this does not read, or a pyproject.toml that does not parse, leaves none known: no case counts as moved."""
    assert danger.collected(_tiny(tmp_path, {"README.md": "x\n", **files}, {"README.md": "y\n"}), "main") == patterns


@pytest.mark.parametrize(("target", "lost"), [("tests/check_b.py", False), ("tests/test_b.py", True), ("tests/core_checks.py", True)])
def test_a_case_moves_where_main_collects(tmp_path, target, lost):
    """A case is credited as moved to a file main's config collects (`check_*.py` here, not the default `test_*.py`)."""
    root = _tiny(tmp_path, {"pyproject.toml": _CHECKS, "tests/check_a.py": _ONE + "\n\n" + _TWO}, {"tests/check_a.py": _TWO, target: _ONE})
    gone = [f for f in _landing(root, "head")["flags"] if f.startswith("removes or changes")]
    assert gone == ([_lost("tests/check_a.py", "test_one")] if lost else [])


def test_the_head_cannot_widen_what_counts(tmp_path):
    """The patterns are main's: a change that widens `python_files` in the same stroke that moves a case is judged by main's."""
    wide = {"pyproject.toml": _PYTEST_TOML.format('python_files = "*.py"'), "tests/check_a.py": _TWO, "tests/core_checks.py": _ONE}
    root = _tiny(tmp_path, {"pyproject.toml": _CHECKS, "tests/check_a.py": _ONE + "\n\n" + _TWO}, wide)
    assert danger.collected(root, "head") == ["*.py"] and danger.collected(root, "main") == ["check_*.py"]
    flags = _landing(root, "head")["flags"]
    assert [f for f in flags if f.startswith("removes or changes")] == [_lost("tests/check_a.py", "test_one")]
    assert _ref("pyproject.toml") in flags, "and the widened config is referee code"


def test_a_case_is_a_function_or_a_row():
    old = ('import pytest\nCASES = [(1, "a"), (2, "b")]\n\n@pytest.mark.parametrize("n, s", CASES)\ndef test_named(n, s):\n    pass\n\n'
           'class TestK:\n    def test_method(self):\n        pass\n\nasync def test_async():\n    pass\n')
    assert danger._gone(old, old) == []
    assert danger._gone(old, old.replace('(2, "b")', '(3, "b")')) == ["CASES[(2, 'b')]"]
    assert danger._gone(old, old.replace("pass\n\nclass", "assert 1\n\nclass")) == ["test_named"]
    assert danger._gone(old, old.replace("test_method", "test_renamed")) == [], "a rename keeps the body"
    assert danger._gone(old, old.replace("test_method", "test_renamed").replace("self):\n        pass", "self):\n        assert 1")) == [
        "test_method"]
    assert danger._gone(old, old.replace("async def test_async():\n    pass\n", "")) == ["test_async"]
    assert danger._gone(old, old + "\ndef test_more():\n    pass\n") == []
    assert danger._gone(old, "def (") == ["a test file that does not parse"]


def test_attributes_cannot_hide_added_lines(tmp_path):
    """A `.gitattributes` saying -diff or binary turns a text diff into "Binary files differ", and so would a NUL
    byte: the added lines are asked for as text, so an outside host added under either is still flagged."""
    root = tmp_path / "attr-repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.ignorecase", "false")
    _write(root, {".gitattributes": "*.py -diff\n*.sh binary\n", "src/loom/core/a.py": "x = 0\n", "src/loom/core/b.sh": "echo\n"})
    _git(root, "commit", "-q", "-m", "init(unit): root")
    _git(root, "checkout", "-q", "-b", "head")
    _write(root, {"src/loom/core/a.py": 'x = 0\nURL = "https://attr-host.io/x"\n',
                  "src/loom/core/b.sh": "echo\ncurl https://attr-host-two.io/x\n"})
    _git(root, "commit", "-q", "-m", "feat(unit): urls")
    assert danger.added_lines(root, "main", "head", "src/loom/core/a.py") == ['URL = "https://attr-host.io/x"']
    assert [f for f in _landing(root, "head")["flags"] if f.startswith("adds the outside host")] == [
        "adds the outside host attr-host.io in src/loom/core/a.py", "adds the outside host attr-host-two.io in src/loom/core/b.sh"]


def test_a_path_that_cannot_be_read_refuses(repo):
    """A path the diff names exists on the side the status says; one that cannot be read refuses the reading rather
    than reading as empty, which would pass it unseen."""
    with pytest.raises(RuntimeError, match="cannot read no/such/file.md at main"):
        danger.blob(repo, "main", "no/such/file.md")
    with pytest.raises(RuntimeError, match="cannot read"):
        danger._sides(repo, "main", "main", "M", "no/such/file.md")
    assert danger._sides(repo, "main", "main", "A", "README.md") == ("", danger.blob(repo, "main", "README.md"))
    assert danger._sides(repo, "main", "main", "D", "README.md") == (danger.blob(repo, "main", "README.md"), "")


def test_the_output_survives_a_stray_byte(monkeypatch, capsys):
    """A byte git gave us that is no UTF-8 stays printable, as the escape it would be in a path's label."""
    result = {"harm_line": "Harm estimate: x", "authority_line": "Authority: none", "flags": [], "refused": None,
              "holds": [("b", "changes how we work in a\udcffb")]}
    monkeypatch.setattr(danger, "landing", lambda *a, **k: result)
    monkeypatch.setattr(danger, "load_fit", lambda *_: _FIT)
    assert danger.main(["outcome", "--repo", ".", "--base", "main"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "hold\tb\tchanges how we work in a\\udcffb"


@pytest.mark.parametrize(("same", "other"), [
    ("a b c", "a\nb\nc"), ("a\n\n\nb", "a\n\nb"), ("a\nb\n", "a\nb"), ("1. a b\n2. c", "1. a\nb\n2. c"),
    ("# h\n\ntext", "# h\n\n\ntext\n"), ("```\nx\n```", "```\nx\n```\n"), ("\n\na b", "a b"),
    ("1. a\n    b", "1. a b"), ("1. a\n   b", "1. a\nb"), ("a\n\n  b", "a\n\nb"),
], ids=lambda v: repr(v))
def test_a_rewrap_reads_the_same(same, other):
    assert danger._shape(same) == danger._shape(other)


@pytest.mark.parametrize(("old", "new"), [
    ("a\n\nb", "a b"), ("1. a\n2. b", "1. a 2. b"), ("# h\n\ntext", "# h text"), ("## h", "### h"), ("a b", "    a b"),
    ("x\n\n    a b", "x\n\na b"), ("a\nb", "a\r\nb"), ("a\n> b", "a > b"), ("a\n| b |", "a | b |"), ("a\n- b", "a - b"),
    ("a\n## h", "a ## h"), ("a\n```\n```", "a ``` ```"), ("1. a", "- a"),
    ("```\nx y\n```", "```\nx\ny\n```"), ("```\nx\n```", "``` x ```"), ("a\n===", "a ==="),
], ids=lambda v: repr(v))
def test_a_structure_change_reads_different(old, new):
    """The words are the same (bar the markers themselves): where a paragraph, a rule, a heading, a quote or a code
    block starts, and the line endings, are decision text too."""
    assert danger._shape(old) != danger._shape(new)


def test_a_rename_among_other_changes(repo):
    """Each entry of `git diff -M --raw -z` is read whole: a rename takes three fields, any other change two."""
    _branch(repo, "renamed_and_edited", {"tests/test_plain.py": "def test_a():\n    assert 1\n", "README.md": "changed\n"},
            moves=[("src/loom/core/big.py", "src/loom/core/b.py")])
    assert sorted(danger.moves(repo, "main", "renamed_and_edited")) == [
        ("M", "README.md", "README.md", False), ("M", "tests/test_plain.py", "tests/test_plain.py", False),
        ("R", "src/loom/core/b.py", "src/loom/core/big.py", True)]
    assert sorted(danger.touched(repo, "main", "renamed_and_edited", _MANIFEST).items()) == [
        ("README.md", "prose"), ("tests/test_plain.py", "test")]


def test_the_numbers_a_gate_file_sets():
    """Every number a named constant sets, labelled by where it sits: a literal, a tuple or list element, a call's
    argument, a dict value. A file that does not parse sets none, so a cap it held reads as removed."""
    text = "A = (1, 2)\nB = [3]\nC = dict(a=4)\nD = {'k': 5}\nE = 6\nF = 'x'\nOTHER = 7\nG, H = 8, 9\n"
    assert danger._numbers("scripts/x.py", text, ("A", "B", "C", "D", "E", "F", "G", "H")) == {
        "A[0]": 1, "A[1]": 2, "B[0]": 3, "C.a": 4, "D['k']": 5, "E": 6, "G": 8, "H": 9}
    assert danger._deny("not json") == set() and danger._deny('{"permissions": {}}') == set()
    assert danger._deny('{"permissions": {"deny": ["a", "b"]}}') == {"a", "b"}
    assert danger._classes_in("def (") == {} and danger._classes_in("x = 1\n") == {}
    assert danger._classes_in('CLASSES = {"a": ("b/",)}\n') == {"a": ("b/",)}
    assert danger._numbers("scripts/x.py", "I, J = make()\nK, L = (1, 2), 3\n", ("I", "J", "K", "L")) == {"K[0]": 1, "K[1]": 2, "L": 3}
    assert danger._numbers("scripts/x.py", "def (", ("A",)) == {}
    assert danger._numbers("kinds.toml", "[a\nb = 1", ()) == {}
    assert danger._numbers("kinds.toml", "[a]\nb = 1\nc = 'x'\n[d.e]\nf = 2.5\n", ()) == {"a.b": 1, "d.e.f": 2.5}


def test_a_parametrized_case_is_its_row():
    """A parametrize list is read as rows, so changing a row names the row; renaming a shared list, changing `ids=` or
    moving rows changes nothing; a keyword that changes what the test is (`indirect=`), a computed list or a list
    from another module does."""
    base = 'import pytest\nfrom other import ROWS\n\n\n@pytest.mark.parametrize("n", {})\ndef test_x(n):\n    pass\n'
    shared = 'import pytest\nCASES = [1, 2]\n\n\n@pytest.mark.parametrize("n", CASES)\ndef test_x(n):\n    pass\n'
    assert danger._gone(shared, shared.replace("CASES", "ROWS")) == ["CASES[1]", "CASES[2]"], "its rows, not the test"
    assert danger._gone(base.format("ROWS"), base.format("OTHER")) == ["test_x"]
    assert danger._gone(base.format("range(3)"), base.format("range(4)")) == ["test_x"]
    assert danger._gone(base.format("range(3)"), base.format("range(3)")) == []
    listed = base.format("[1, 2]")
    assert danger._gone(listed.replace("[1, 2])", '[1, 2], ids=["a", "b"])'), listed.replace("[1, 2])", '[1, 2], ids=["c", "d"])')) == []
    assert danger._gone(listed.replace("[1, 2])", "[1, 2], indirect=False)"), listed.replace("[1, 2])", "[1, 2], indirect=True)")) == ["test_x"]
    keyword = base.format("argvalues=[1, 2]")
    assert danger._gone(keyword, keyword.replace("[1, 2]", "[1]")) == ["test_x[2]"]
    assert danger._gone(listed, listed.replace("[1, 2]", "[2, 1]")) == []


def test_a_long_row_is_cut_at_forty():
    """A case is named for what it says, cut at 40 characters with an ellipsis, so a sentence can list it."""
    rows = lambda text: f'import pytest\n\n\n@pytest.mark.parametrize("s", [{text!r}])\ndef test_x(s):\n    pass\n'
    edge = "a" * 38  # the row's source is the string with its two quotes: 40 characters
    assert danger._gone(rows(edge), rows(edge + "b")) == [f"test_x[{edge!r}]"]
    over = "a" * 39
    (name,) = danger._gone(rows(over), rows(over + "b"))
    assert name == "test_x[" + repr(over)[:40] + "…]", name


def test_a_long_skip_is_cut_at_sixty():
    old = "import pytest\n\n\ndef test_a():\n    pass\n"
    for length, ellipsis in ((60, ""), (61, "…")):
        stmt = "x = pytest.importorskip('" + "m" * (length - 27) + "')"
        assert len(stmt) == length
        (got,) = danger._skips(old.replace("\n\n\ndef", f"\n{stmt}\n\n\ndef")).elements()
        assert got == stmt[:60] + ellipsis
