"""What a subagent may delete or move in its own worktree (scripts/path_guard.py, the delete fence).

A worker's cwd is in `<main>/.claude/worktrees/<unit>/`: there it may `rm` and `mv`, and nowhere else but its own scratch
folder. The cases run `refusals()` against a throwaway main checkout with two unit worktrees, a linked worktree kept
elsewhere, an outside directory and symlinks. The header cases pin what the fence says it cannot read, braces
included. tests/test_tracker_guard.py holds the rest of the fence.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import path_guard  # noqa: E402

pytestmark = pytest.mark.tooling


def _git(repo: Path, *argv: str) -> None:
    subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """A main checkout with unit worktrees u1 (the worker's) and u2, a linked worktree outside `.claude/worktrees/`, an
    outside directory, and in u1: an untracked test file, a link to the outside and a link to u2."""
    root = tmp_path_factory.mktemp("fence").resolve()
    main, outside = root / "main", root / "outside"
    main.mkdir()
    outside.mkdir()
    for argv in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"]):
        _git(main, *argv)
    (main / "src").mkdir()
    (main / "src" / "x.py").write_text("x\n")
    for argv in (["add", "."], ["commit", "-q", "-m", "init"], ["worktree", "add", "-q", "-b", "u1", ".claude/worktrees/u1"],
                 ["worktree", "add", "-q", "-b", "u2", ".claude/worktrees/u2"], ["worktree", "add", "-q", "-b", "kept", "../kept"]):
        _git(main, *argv)
    u1, u2, kept = main / ".claude" / "worktrees" / "u1", main / ".claude" / "worktrees" / "u2", root / "kept"
    (u1 / "tests").mkdir()
    (u1 / "tests" / "test_log_cycle.py").write_text("untracked\n")
    (u1 / "a.txt").write_text("a\n")
    (u1 / "sub").mkdir()
    (u2 / "b.txt").write_text("b\n")
    (outside / "keep.txt").write_text("keep\n")
    (u1 / "link").symlink_to(outside)
    (u1 / "sibling").symlink_to(u2)
    return SimpleNamespace(root=root, main=main, wt=u1, u2=u2, kept=kept, outside=outside)


def _refused(world, command: str, cwd: Path | None = None) -> bool:
    """Is the command refused to a subagent working in `cwd` (default: u1)? `{wt}`, `{u2}` ... stand for the paths; any
    other brace is the command's own."""
    for name, value in vars(world).items():
        command = command.replace("{" + name + "}", str(value))
    return bool(path_guard.refusals(command, str(cwd or world.wt)))


# --- inside its own worktree ---------------------------------------------------------------------------------

_ALLOWED = [
    "rm tests/test_log_cycle.py", "rm -f tests/test_log_cycle.py", "rm {wt}/tests/test_log_cycle.py",  # its own untracked file
    "cd tests && rm test_log_cycle.py", "rm -rf sub", "rm *", "rm -f *.pyc",  # a `*` is no dotfile's
    "mv a.txt b.txt", "mv a.txt sub/", "mv {wt}/a.txt {wt}/sub/c.txt", "mv -t sub a.txt", "rm sibling",  # the link, not its target
    "find sub -delete", "find sub -type f -exec rm {} +", "find tests -name '*.pyc' -execdir mv {} sub/ ;",  # a find below the top level
    "find . -name x", "find . -type f -exec grep -l y {} +", "find -P . -name x",  # at the top level, nothing erased
]


@pytest.mark.parametrize("command", _ALLOWED)
def test_it_may_remove_and_move_its_own(world, command):
    assert not _refused(world, command)


# --- everything else stays refused -----------------------------------------------------------------------------

_REFUSED = [
    ("into another worktree", "rm {u2}/b.txt"), ("a whole other worktree", "rm -rf {u2}"),
    ("another worktree, relative", "rm ../u2/b.txt"), ("a move into another worktree", "mv a.txt {u2}/"),
    ("a move out of another worktree", "mv {u2}/b.txt ."), ("a relative move into another", "mv a.txt ../u2/"),
    ("the main checkout", "rm {main}/src/x.py"), ("a move into the main checkout", "mv a.txt {main}/src/"),
    ("a move out of the main checkout", "mv {main}/src/x.py ."),
    ("the .git file", "rm .git"), ("the .git file, dotted", "rm -f ./.git"), ("the .git file, absolute", "rm {wt}/.git"),
    ("the .git file, round about", "rm sub/../.git"), ("a move of the .git file", "mv .git moved"),
    ("a dot pattern", "rm -f .*"), ("a dot pattern that spells .git", "rm .g*"), ("a bracket that spells .git", "rm [.]git"),
    ("a climb out", "rm -rf ../.."), ("a climb past the worktree", "rm sub/../../u2/b.txt"),
    ("a symlink to the outside", "rm link/keep.txt"), ("through a symlink, whole", "rm -rf link/"),
    ("a move through a symlink", "mv a.txt link/"), ("a symlink to another worktree", "rm sibling/b.txt"),
    ("a symlink to another worktree, moved into", "mv a.txt sibling/"),
    # a find that erases from the worktree's top level takes the .git file with the rest
    ("a find deleting from the top", "find . -delete"), ("a find deleting .git by name", "find . -maxdepth 1 -name .git -delete"),
    ("a find removing every file", "find . -type f -exec rm {} +"), ("a find moving from the top", "find . -execdir mv {} sub/ ;"),
    ("a find from the worktree's path", "find {wt} -delete"), ("a find from a climb back to the top", "find sub/.. -delete"),
    ("a find from the top, in a subdirectory", "cd sub && find .. -exec rm {} ;"), ("a find from a path through a link that ends at the top", "find sibling/../u1/ -delete"),
    ("a find with a name filter (it fails closed)", "find . -name '*.pyc' -delete"), ("a find that hands each path to a shell", "find . -exec sh -c 'ls' _ {} ;"),
]


@pytest.mark.parametrize("command", [c[1] for c in _REFUSED], ids=[c[0] for c in _REFUSED])
def test_it_may_not_reach_further(world, command):
    assert _refused(world, command)


def test_the_header_names_the_find_rule(world):
    assert _refused(world, "find . -delete") and not _refused(world, "find sub -delete")
    assert "a find that erases" in _HEADER and "from the worktree's top level" in _HEADER and "`.git`" in _HEADER


def test_only_a_unit_worktree_counts(world):
    """Its own worktree is the unit's, a child of the main checkout's `.claude/worktrees/`: the main checkout is
    nobody's, and a linked worktree kept elsewhere is not a unit's (and is not named by anything the command says)."""
    assert path_guard.worktree_of(str(world.wt / "tests")) == str(world.wt)
    assert path_guard.worktree_of(str(world.main)) is None
    assert path_guard.worktree_of(str(world.kept)) is None
    assert _refused(world, "rm a.txt", cwd=world.main)
    assert not (world.kept / "a.txt").exists() and _refused(world, "rm a.txt", cwd=world.kept)
    assert _refused(world, "cd {wt} && rm a.txt", cwd=world.main)  # a cd the command makes claims no worktree


# --- the header says what the fence cannot read ------------------------------------------------------------------

_HEADER = " ".join((_ROOT / "scripts" / "path_guard.py").read_text(encoding="utf-8").split("\nimport functools")[0].split())
# (a command refused because it cannot be read, the words the header must hold for it)
_UNREADABLE = [
    ("rm $PICKED", "a variable or a command's output as an operand"), ("rm */../x", "a pattern before `..`"),
    ("ls | xargs rm", "xargs on standard input"), ("echo rm | bash", "a script piped into a shell"),
    ("find -L . -delete", "`find -L` that erases"), ("rm " + "{a,b}" * 9, "a brace list of more than 256 words"),
    ("rm 'unclosed", "quoting that does not close"),
]


@pytest.mark.parametrize(("command", "named"), _UNREADABLE, ids=[c[1] for c in _UNREADABLE])
def test_the_header_names_what_is_unreadable(world, command, named):
    assert _refused(world, command)
    assert named in _HEADER, f"path_guard.py's header does not name why {command!r} is refused"
    assert "braces expanded" in _HEADER and "Refused because unreadable" in _HEADER


@pytest.mark.parametrize(("word", "expanded"), [
    ("{a,a}", ["a"]), ("{b,a,b}", ["b", "a"]), ("{a,b}{a,b}", ["aa", "ab", "ba", "bb"]), ("{x,x}/{y,y}", ["x/y"]),
    ("{a,a}" * 9, ["a" * 9]),  # the words are counted once each: 512 spellings of one are not too many
])
def test_a_brace_word_is_listed_once(word, expanded):
    assert path_guard.braces(word) == expanded
