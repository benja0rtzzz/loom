"""The content-kinds checker (ADR 0014): `scripts/kinds.py` over `kinds.toml`.

Units run `check`, `file_problems` and `parse_manifest` in process on small
manifests and an in-memory source; the staged path, the PR size and the allowlist
run against throwaway git repos; the last group holds the real manifest to the
real tree. Cases that spawn the script carry the `tooling` marker.
"""

from __future__ import annotations

import dataclasses
import re
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from .support import copy_tree

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import kinds  # noqa: E402

pytestmark = pytest.mark.tooling

_TREE_TABLE = '[tree]\nallow = [".venv", "__pycache__", ".claude/worktrees", ".DS_Store"]\n'
_MEMORY_TABLE = """\
[memory]
index = "MEMORY.md"
index_max_lines = 3
index_max_line_chars = 20
file_max_words = 5
frontmatter = ["name", "metadata.type"]
"""
_BASE = _TREE_TABLE + _MEMORY_TABLE


def manifest(*tables: str) -> kinds.Manifest:
    return kinds.parse_manifest(_BASE + "\n".join(tables))


class Mem:
    """An in-memory source: what `check` reads, with no git behind it."""

    def __init__(self, files: dict[str, str], root: Path = Path(".")):
        self.files = {p: t.encode() for p, t in files.items()}
        self.paths = sorted(self.files)
        self.root = root

    def read(self, paths):
        return {p: self.files[p] for p in paths}


def words(n: int) -> str:
    return " ".join(f"w{i}" for i in range(n)) + "\n"


# --- the manifest -------------------------------------------------------------------

_MALFORMED = [
    ("not_toml", "[kind", "not valid TOML"),
    ("unknown_table", '[extra]\nx = 1\n[kind.a]\nglobs = ["a"]\nper_file = 1\n', "unknown top-level table"),
    ("no_kind", "", "no [kind.*] table"),
    ("unknown_key", '[kind.a]\nglobs = ["a"]\nper_file = 1\nbudget = 2\n', "unknown key(s) budget"),
    ("checks_nothing", '[kind.a]\nglobs = ["a"]\n', "kind.a: checks nothing"),
    ("empty_globs", "[kind.a]\nglobs = []\nper_file = 1\n", "kind.a: globs is empty"),
    ("bad_unit", '[kind.a]\nglobs = ["a"]\nper_file = 1\nunit = "pages"\n', "unit must be one of"),
    ("zero_budget", '[kind.a]\nglobs = ["a"]\nper_file = 0\n', "per_file must be a positive integer"),
    ("bad_regex", '[kind.a]\nglobs = ["a"]\nrequire = ["("]\n', "is not a regex"),
    ("two_generators", '[kind.a]\nglobs = ["a"]\ncheck = ["x"]\nregenerate = ["y"]\n', "set one"),
    ("generated_wildcard", '[kind.a]\nglobs = ["a*"]\ncheck = ["x"]\n', "exactly one file"),
    ("generated_two", '[kind.a]\nglobs = ["a", "b"]\ncheck = ["x"]\n', "exactly one file"),
    ("code_type", '[kind.a]\nglobs = ["a"]\nper_file = 1\ncode = "no"\n', "code must be true or false"),
    ("a_pr_table", '[pr]\nmax_changed_lines = 10\n[kind.a]\nglobs = ["a"]\nper_file = 1\n', "unknown top-level table(s) pr"),
]


@pytest.mark.parametrize(("text", "needle"), [c[1:] for c in _MALFORMED], ids=[c[0] for c in _MALFORMED])
def test_malformed_manifest_is_refused(text, needle):
    with pytest.raises(kinds.ManifestError, match=re.escape(needle)):
        kinds.parse_manifest(_BASE + text)


@pytest.mark.parametrize("keep", [(_TREE_TABLE,), (_MEMORY_TABLE,)], ids=["no_memory", "no_tree"])
def test_manifest_needs_its_tables(keep):
    with pytest.raises(kinds.ManifestError):
        kinds.parse_manifest("".join(keep) + '[kind.a]\nglobs = ["a"]\nper_file = 1\n')


# --- globs ---------------------------------------------------------------------------

_GLOBS = [
    ("src/**/*.py", "src/a.py", True),
    ("src/**/*.py", "src/a/b/c.py", True),
    ("src/**/*.py", "src/a.txt", False),
    ("*.md", "docs/a.md", False),
    ("docs/*.md", "docs/a/b.md", False),
    ("**/pyproject.toml", "pyproject.toml", True),
    ("**/pyproject.toml", "a/b/pyproject.toml", True),
    ("connectors/*/CHARTER.md", "connectors/adapters/CHARTER.md", True),
    ("connectors/*/CHARTER.md", "connectors/a/b/CHARTER.md", False),
    ("clients/**", "clients/viewer/app.js", True),
    ("d/[0-9][0-9]-*.md", "d/12-x.md", True),
    ("d/[0-9][0-9]-*.md", "d/1a-x.md", False),
    ("d/[!0-9]*.md", "d/a.md", True),
    ("a?c", "a/c", False),
    ("a.b", "axb", False),
]


@pytest.mark.parametrize(("glob", "path", "hit"), _GLOBS)
def test_glob_matching(glob, path, hit):
    assert bool(kinds.glob_regex(glob).match(path)) is hit


def test_one_kind_per_path_is_visible():
    m = manifest('[kind.a]\nglobs = ["*.md"]\nper_file = 1\n', '[kind.b]\nglobs = ["x.md", "y.py"]\nper_file = 1\n')
    assert [k.name for k in m.kinds_of("x.md")] == ["a", "b"]
    assert [k.name for k in m.kinds_of("y.py")] == ["b"]
    assert m.kinds_of("z.txt") == []


def test_exclude_removes_a_path():
    m = manifest('[kind.a]\nglobs = ["*.md"]\nexclude = ["x.md"]\nper_file = 1\n')
    assert m.kinds_of("x.md") == [] and len(m.kinds_of("y.md")) == 1


# --- what one file may be --------------------------------------------------------------


def kind(**fields) -> kinds.Kind:
    return manifest("[kind.k]\nglobs = [\"*\"]\n" + "".join(f"{k} = {v}\n" for k, v in fields.items())).kinds[0]


def test_words_count_as_wc_does():
    data = "a\u00a0b c\n".encode()  # a no-break space is not whitespace to `wc -w` in the C locale
    counted = subprocess.run(["wc", "-w"], input=data, capture_output=True, env={"LC_ALL": "C"}).stdout
    assert kinds.measure("words", data) == int(counted) == 2


@pytest.mark.parametrize(
    ("unit", "data", "n"),
    [("words", b"a b\nc\n", 3), ("lines", b"a\nb\nc", 3), ("lines", b"a\r\nb\r\n", 2), ("bytes", b"abc", 3)],
)
def test_measure(unit, data, n):
    assert kinds.measure(unit, data) == n


@pytest.mark.parametrize(("unit", "ok", "over"), [("words", 5, 6), ("lines", 5, 6), ("bytes", 5, 6)])
def test_per_file_budget_is_inclusive(unit, ok, over):
    k = kind(unit=f'"{unit}"', per_file=5)
    make = {"words": lambda n: b" ".join([b"w"] * n), "lines": lambda n: b"x\n" * n, "bytes": lambda n: b"x" * n}[unit]
    assert kinds.file_problems(k, "f", make(ok)) == []
    (problem,) = kinds.file_problems(k, "f", make(over))
    assert problem == f"{over} {unit}, over the 5-{unit[:-1]} budget of kind 'k'"


def doc(lines: int) -> bytes:
    return ('"""' + "\n".join(f"L{i}." for i in range(lines)) + '\n"""\nx = 1\n').encode()


def test_docstring_cap():
    k = kind(docstring_lines=15)
    assert kinds.file_problems(k, "m.py", doc(15)) == []
    (problem,) = kinds.file_problems(k, "m.py", doc(16))
    assert "module docstring is 16 lines, over the 15-line budget" in problem


@pytest.mark.parametrize(
    ("path", "data"),
    [("m.py", b"x = 1\n"), ("m.py", b"def broken(:\n"), ("m.txt", doc(40)), ("m.py", b'"""one line."""\n')],
    ids=["none", "unparseable", "not_python", "short"],
)
def test_docstring_cap_lets_these_pass(path, data):
    assert kinds.file_problems(kind(docstring_lines=15), path, data) == []


def test_test_name_limit():
    k = kind(test_name_max=40)
    at, over = "test_" + "x" * 35, "test_" + "x" * 36
    assert kinds.file_problems(k, "t.py", f"def {at}(): pass\n".encode()) == []
    (problem,) = kinds.file_problems(k, "t.py", f"def {over}(): pass\n".encode())
    assert f"test name {over} is 41 characters, over the 40 limit" in problem


def test_test_name_scopes():
    k = kind(test_name_max=10)
    long = "test_" + "x" * 20
    assert kinds.file_problems(k, "t.py", f"class C:\n    def {long}(self): pass\n".encode())
    assert kinds.file_problems(k, "t.py", f"async def {long}(): pass\n".encode())
    assert not kinds.file_problems(k, "t.py", f"def test_a():\n    def {long}(): pass\n".encode())
    assert not kinds.file_problems(k, "t.py", f"def helper_{'x' * 20}(): pass\n".encode())


def test_required_shape():
    k = kind(require="['^# ', '^Verify']")
    assert kinds.file_problems(k, "f", b"# t\nVerify x\n") == []
    assert len(kinds.file_problems(k, "f", b"# t\n")) == 1
    assert len(kinds.file_problems(k, "f", b"t\n")) == 2


_FRONT = [
    ("---\nname: a\nmetadata:\n  type: user\n---\nbody\n", []),
    ('---\nname: a\ndescription: "x: y"\nmetadata:\n  type: user\n---\n', []),
    ("---\nname: a\n---\n", ["metadata.type"]),
    ("---\nname: a\nmetadata:\n---\n", ["metadata.type"]),
    ("---\nname:\nmetadata:\n  type: u\n---\n", ["name"]),
    ("---\nname: a\nmetadata: flat\n---\n", ["metadata.type"]),
    ("no frontmatter\n", ["name", "metadata.type"]),
    ("---\nname: a\nnever closed\n", ["name", "metadata.type"]),
]


@pytest.mark.parametrize(("text", "lacks"), _FRONT, ids=range(len(_FRONT)))
def test_frontmatter(text, lacks):
    assert kinds.frontmatter_lacks(text, ["name", "metadata.type"]) == lacks


# --- one commit, or the whole tree ---------------------------------------------------------

_DOCS = '[kind.docs]\nglobs = ["*.md"]\nper_file = 5\ntotal = 8\n'
_CODE = '[kind.code]\nglobs = ["*.py"]\ndocstring_lines = 3\n'
_KINDS_FILE = '[kind.manifest]\nglobs = ["kinds.toml"]\nunit = "lines"\nper_file = 99\n'


def test_a_path_with_no_kind_is_refused():
    problems = kinds.check(manifest(_DOCS), Mem({"a.md": "x", "stray.txt": "x"}))
    assert problems == ["stray.txt: matches no kind in kinds.toml; add the kind there, or keep the path out of the tree"]


def test_a_path_in_two_kinds_is_refused():
    twin = '[kind.twin]\nglobs = ["a.*"]\nper_file = 9\n'
    (problem,) = kinds.check(manifest(_DOCS, twin), Mem({"a.md": "x"}))
    assert problem == "a.md: matches 2 kinds (docs, twin); a path has exactly one"


def test_a_total_is_a_kind_wide_budget():
    files = {"a.md": words(5), "b.md": words(4)}  # each within 5, together over 8
    (problem,) = kinds.check(manifest(_DOCS), Mem(files))
    assert problem == "kind 'docs': 9 words in 2 files, over the 8-word total budget"


def test_a_commit_sums_touched_kinds():
    legacy = {"a.md": words(5), "b.md": words(4), "x.py": "x = 1\n"}
    assert kinds.check(manifest(_DOCS, _CODE), Mem(legacy), staged=["x.py"]) == []
    assert len(kinds.check(manifest(_DOCS, _CODE), Mem(legacy), staged=["a.md"])) == 1
    assert len(kinds.check(manifest(_DOCS, _CODE), Mem(legacy))) == 1  # the whole tree always does


def test_a_commit_checks_only_what_it_stages():
    files = {"a.md": words(7), "b.md": words(1)}
    m = manifest(_DOCS.replace("total = 8", "total = 20"))
    assert kinds.check(m, Mem(files), staged=["b.md"]) == []
    assert kinds.check(m, Mem(files), staged=["a.md"]) == ["a.md: 7 words, over the 5-word budget of kind 'docs'"]
    assert len(kinds.check(m, Mem(files))) == 1


def test_a_manifest_commit_rechecks_all():
    files = {"a.md": words(7), "kinds.toml": "x"}
    m = manifest(_DOCS.replace("total = 8", "total = 20"), _KINDS_FILE)
    assert len(kinds.check(m, Mem(files), staged=["kinds.toml"])) == 1


def test_a_kind_without_a_path_is_unchecked():
    assert kinds.check(manifest(_DOCS, _CODE), Mem({"a.md": "x"})) == []


def test_generated_file_is_compared(tmp_path):
    gen = f'[kind.gen]\nglobs = ["g.txt"]\nregenerate = ["{sys.executable}", "-c", "print(\'ok\')"]\n'
    assert kinds.check(manifest(gen), Mem({"g.txt": "ok\n"}, tmp_path)) == []
    (problem,) = kinds.check(manifest(gen), Mem({"g.txt": "old\n"}, tmp_path))
    assert problem.startswith("g.txt: differs from `") and problem.endswith("regenerate it and stage the result")


def test_generated_check_uses_exit_status(tmp_path):
    gen = f'[kind.gen]\nglobs = ["g.txt"]\ncheck = ["{sys.executable}", "-c", "raise SystemExit(3)"]\n'
    (problem,) = kinds.check(manifest(gen), Mem({"g.txt": "x"}, tmp_path))
    assert problem.startswith("g.txt: `") and "failed (exit status 3)" in problem
    assert kinds.check(manifest(gen), Mem({"g.txt": "x"}, tmp_path), skip_generated=True) == []


def test_generated_waits_until_staged(tmp_path):
    gen = f'[kind.gen]\nglobs = ["g.txt"]\ncheck = ["{sys.executable}", "-c", "raise SystemExit(1)"]\n'
    files = {"g.txt": "x", "a.md": "y"}
    m = manifest(gen, _DOCS)
    assert kinds.check(m, Mem(files, tmp_path), staged=["a.md"]) == []
    assert len(kinds.check(m, Mem(files, tmp_path), staged=["g.txt"])) == 1


def test_generated_command_that_will_not_run(tmp_path):
    gen = '[kind.gen]\nglobs = ["g.txt"]\ncheck = ["no-such-generator-x"]\n'
    (problem,) = kinds.check(manifest(gen), Mem({"g.txt": "x"}, tmp_path))
    assert "cannot run no-such-generator-x" in problem


# --- git: the index, the PR size, the allowlist ------------------------------------------------


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return done.stdout


@pytest.fixture(scope="module")
def _template(tmp_path_factory):
    """One repo with a commit, built once per module; each test gets a copy."""
    root = tmp_path_factory.mktemp("kinds-template")
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    (root / "README.md").write_text("hello\n")
    git(root, "add", "README.md")
    git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def repo(tmp_path, _template):
    """A copy of the template under `tmp_path/repo`, so a manifest can sit beside it."""
    root = tmp_path / "repo"
    copy_tree(_template, root)
    return root


def test_index_source_reads_the_blobs(repo):
    (repo / "a.md").write_text("staged\n")
    git(repo, "add", "a.md")
    (repo / "a.md").write_text("working tree only\n")
    source = kinds.IndexSource(repo)
    assert source.paths == ["README.md", "a.md"]
    assert source.read(["a.md", "README.md"]) == {"a.md": b"staged\n", "README.md": b"hello\n"}
    assert kinds.TreeSource(repo).read(["a.md"]) == {"a.md": b"working tree only\n"}


def test_index_source_reads_binary_blobs(repo):
    blob = bytes(range(256)) * 3 + b"\n"
    (repo / "b.bin").write_bytes(blob)
    git(repo, "add", "b.bin")
    assert kinds.IndexSource(repo).read(["b.bin"]) == {"b.bin": blob}


def test_staged_paths_leave_deletions_out(repo):
    (repo / "a.md").write_text("x\n")
    git(repo, "add", "a.md")
    git(repo, "rm", "-q", "--cached", "README.md")
    assert kinds.staged_paths(repo) == ["a.md"]


def stage(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(repo, "add", name)


def test_code_is_a_kind_that_says_so():
    """`code = false` marks tests, generated files and fixtures: no executable change (scripts/danger.py reads it)."""
    both = manifest('[kind.test]\nglobs = ["tests/**/*.py"]\ndocstring_lines = 3\ncode = false\n',
                    '[kind.src]\nglobs = ["*.py"]\ndocstring_lines = 3\n')
    assert both.kind("test").code is False and both.kind("src").code is True


_ALLOW = (".venv", "__pycache__", ".claude/worktrees", ".DS_Store", "*.egg-info")
_ALLOWED = [
    (".venv/", True),
    (".venv/lib/x.py", True),
    ("src/loom/__pycache__/", True),
    ("a/b/.DS_Store", True),
    (".claude/worktrees/", True),
    (".claude/worktrees/lane-x/a.py", True),
    ("x.egg-info/", True),
    ("sub/.claude/worktrees/", False),  # anchored at the root
    (".claude/agents/new.md", False),
    ("notes.txt", False),
    ("docs/briefs/", False),
    ("venv/", False),
    (".venv-old/", False),
]


@pytest.mark.parametrize(("path", "ok"), _ALLOWED)
def test_allowlist_matching(path, ok):
    assert kinds.allowed(path, _ALLOW) is ok


def test_untracked_lists_what_is_left_over(repo):
    (repo / ".gitignore").write_text("ignored.log\n.venv\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-q", "-m", "ignore")
    (repo / "ignored.log").write_text("x\n")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "f").write_text("x\n")
    (repo / "stray.txt").write_text("x\n")
    (repo / "newdir").mkdir()
    (repo / "newdir" / "n.txt").write_text("x\n")
    (repo / "README.md").write_text("tracked modification\n")
    assert kinds.untracked(repo, _ALLOW) == ["ignored.log", "newdir/n.txt", "stray.txt"]


def test_a_clean_checkout_has_nothing_left(repo):
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "x.pyc").write_text("x")
    assert kinds.untracked(repo, _ALLOW) == []


# --- the command line -----------------------------------------------------------------------------

_SCRIPT = _ROOT / "scripts" / "kinds.py"


def run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(_SCRIPT), *args], cwd=repo, capture_output=True, text=True)


def test_direct_run_without_tomllib(monkeypatch):
    monkeypatch.setitem(sys.modules, "tomllib", None)  # none before Python 3.11
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(str(_SCRIPT), run_name="__main__")
    assert "run it through uv" in str(stop.value) and "--python '>=3.11'" in str(stop.value)
    with pytest.raises(ImportError):  # imported, it stays the loud import error
        runpy.run_path(str(_SCRIPT), run_name="kinds_probe")


def test_direct_run_under_old_python():
    old = Path("/usr/bin/python3")  # what a bare `python3 scripts/kinds.py` finds
    probe = [str(old), "-c", "import sys; sys.exit(sys.version_info >= (3, 11))"]
    if not old.exists() or subprocess.run(probe).returncode:
        pytest.skip("no Python before 3.11 at /usr/bin/python3")
    done = subprocess.run([str(old), str(_SCRIPT), "tree"], capture_output=True, text=True)
    assert done.returncode == 1 and "run it through uv" in done.stderr and "Traceback" not in done.stderr


def test_cli_staged_reads_the_index_manifest(repo):
    text = _BASE + _DOCS + _KINDS_FILE
    stage(repo, {"kinds.toml": text, "a.md": "x\n", "stray.txt": "x\n"})
    result = run(repo, "staged")
    assert result.returncode == 1
    assert "stray.txt: matches no kind" in result.stderr and "a.md" not in result.stderr
    git(repo, "rm", "-q", "--cached", "stray.txt")
    assert run(repo, "staged").returncode == 0


def test_cli_staged_without_a_manifest(repo):
    stage(repo, {"a.md": "x\n"})
    result = run(repo, "staged")
    assert result.returncode == 1 and "kinds.toml: not in the index" in result.stderr


def test_cli_a_bad_manifest_is_exit_2(repo, tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[kind")
    result = run(repo, "tree", "--manifest", str(bad))
    assert result.returncode == 2 and "not valid TOML" in result.stderr


def test_cli_has_no_pr_size(repo, tmp_path):
    manifest_file = tmp_path / "m.toml"
    manifest_file.write_text(_BASE + _DOCS)
    result = run(repo, "pr-size", "--manifest", str(manifest_file), "--base", "HEAD")
    assert result.returncode == 2 and "invalid choice" in result.stderr


def test_cli_untracked_names_the_leftovers(repo, tmp_path):
    manifest_file = tmp_path / "m.toml"
    manifest_file.write_text(_BASE + _DOCS)
    (repo / "stray.txt").write_text("x\n")
    result = run(repo, "untracked", str(repo), "--manifest", str(manifest_file))
    # the paths are data, on stdout one a line; the hint is a diagnostic, on stderr (pr-land.sh lists stdout only)
    assert result.returncode == 1 and result.stdout == "stray.txt\n"
    assert "Move each out of the checkout" in result.stderr and "stray.txt" not in result.stderr
    (repo / "stray.txt").unlink()
    assert run(repo, "untracked", str(repo), "--manifest", str(manifest_file)).returncode == 0


# --- the real manifest, held to the real tree ----------------------------------------------------------

_REAL = kinds.load_manifest(kinds.default_manifest_path())


def test_the_tree_keeps_its_manifest():
    """Every tracked path has exactly one kind and keeps its budget and shape."""
    assert kinds.check(_REAL, kinds.TreeSource(_ROOT), skip_generated=True) == []


def test_generated_files_are_current():
    """The lockfile regenerates to itself; docs/schema.md, the other generated kind, is
    compared by tests/test_schema_doc.py through the same kind (one regeneration, not two)."""
    generated = [k for k in _REAL.kinds if k.regenerate or k.check]
    assert {k.name for k in generated} == {"schema-doc", "lockfile"}
    lock = dataclasses.replace(_REAL, kinds=(_REAL.kind("lockfile"),))
    assert kinds.check_generated(lock, kinds.TreeSource(_ROOT)) == []


def test_every_kind_holds_a_path():
    paths = kinds.TreeSource(_ROOT).paths
    idle = [k.name for k in _REAL.kinds if not any(k.matches(p) for p in paths)]
    assert idle == [], f"kinds that no tracked path belongs to: {idle}"


def test_every_py_file_is_docstring_capped():
    uncapped = [
        p for p in kinds.TreeSource(_ROOT).paths
        if p.endswith(".py") and any(k.docstring_lines is None for k in _REAL.kinds_of(p))
    ]
    assert uncapped == []


def test_the_old_caps_live_in_the_manifest():
    assert _REAL.kind("source").docstring_lines == 15
    assert _REAL.kind("adr").per_file, "the ADR word cap lives in the manifest, whose number is the settled one"
    assert _REAL.kind("test").test_name_max == 40
    assert not hasattr(_REAL, "pr_cap"), "no cap on a PR"
    assert (_REAL.memory.index_max_lines, _REAL.memory.index_max_line_chars) == (30, 150)
    assert _REAL.memory.file_max_words == 300


def test_gitignore_is_the_allowlist():
    """What git ignores is what a checkout may hold untracked: one list, written twice."""
    lines = [line.strip().rstrip("/") for line in (_ROOT / ".gitignore").read_text().splitlines()]
    assert sorted(line for line in lines if line and not line.startswith("#")) == sorted(_REAL.allow)


@pytest.mark.parametrize(("held", "clean"), [
    (".claude/scheduled_tasks.lock", True), (".claude/other.lock", False), (".claude/scheduled_tasks.json", False),
    (".claude/scheduled_tasks.lock.bak", False), (".claude/sub/scheduled_tasks.lock", False), ("docs/scheduled_tasks.lock", False),
], ids=["the lock", "a stray", "a sibling", "a backup", "a subfolder", "another folder"])
def test_the_scheduler_lock_is_clean(repo, held, clean):
    """Claude Code's session scheduler holds `.claude/scheduled_tasks.lock` while a session's task is pending: a checkout
    holding only that is clean under the real allowlist, and no other file is, not even a sibling of the same stem, the same
    name in another folder or a backup of it."""
    (repo / ".gitignore").write_text((_ROOT / ".gitignore").read_text())
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-q", "-m", "ignore")
    (repo / held).parent.mkdir(parents=True)
    (repo / held).write_text("x\n")
    result = run(repo, "untracked", str(repo))
    assert (result.returncode, result.stdout) == ((0, "") if clean else (1, held + "\n"))


@pytest.mark.parametrize("held", [None, "log"], ids=["empty", "with a file"])
def test_the_sandbox_directory_is_clean(repo, held):
    """Claude Code's OS sandbox creates `.claude/.cc-writes/` in a checkout (empty, write-protected): a checkout
    holding only that is clean under the real allowlist, which the Stop hook and the landing door read. The
    directory is ignored as the real .gitignore says, so git lists it unless the allowlist names it."""
    (repo / ".gitignore").write_text((_ROOT / ".gitignore").read_text())
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-q", "-m", "ignore")
    sandbox = repo / ".claude" / ".cc-writes"
    sandbox.mkdir(parents=True)
    if held:
        (sandbox / held).write_text("x\n")
    without = [entry for entry in _REAL.allow if entry != ".claude/.cc-writes"]
    assert kinds.untracked(repo, without) == [".claude/.cc-writes/"], "git must list it, or this proves nothing"
    result = run(repo, "untracked", str(repo))
    assert (result.returncode, result.stdout) == (0, "")
