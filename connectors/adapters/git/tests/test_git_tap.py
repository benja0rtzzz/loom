"""The git tap against a real temporary repository: a main checkout and three linked worktrees.

Two worktrees stage the same file, a third is detached with a commit on no branch, and the commits
carry trailers written the way the publish door writes them. Rule 1 of goal 2: the tap only reads,
so the repository's refs, indexes, working trees and objects stay byte for byte as found.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from loom_tap_git import tap
from loom_tap_kit import assert_tap_conforms

ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "A",
       "GIT_AUTHOR_EMAIL": "a@example.test", "GIT_COMMITTER_NAME": "C", "GIT_COMMITTER_EMAIL": "c@example.test"}
FIRST, SECOND, THIRD = "2026-10-01T12:00:00+02:00", "2026-10-02T12:00:00+02:00", "2026-10-03T12:00:00+02:00"
SECOND_MESSAGE = (
    "second commit\n\nthe body\n\nUnit: connectors-2-adapters\nSuite: 12 passed\n"
    "Mutation: broke x; test_y failed\nRuling: one\nRuling: two\n")


def git(where, *args, when=SECOND, check=True):
    env = {**os.environ, **ENV, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    done = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True, env=env, check=check)
    return done.stdout.strip()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class World:
    def __init__(self, root: Path):
        self.root = root
        self.main, self.one, self.two, self.loose = (root / n for n in ("main", "one", "two", "loose"))
        git(root, "init", "-q", "-b", "main", str(self.main), when=FIRST)
        for name in ("a.txt", "b.txt", "dir/c.txt"):
            write(self.main / name, f"{name}\n")
        git(self.main, "add", ".", when=FIRST)
        git(self.main, "commit", "-q", "-m", "first commit\n\nbody\n\nUnit: seed\nSuite: none", when=FIRST)
        write(self.main / "b.txt", "second\n")
        git(self.main, "commit", "-q", "-am", SECOND_MESSAGE)
        git(self.main, "worktree", "add", "-q", "-b", "feat-one", str(self.one))
        git(self.main, "worktree", "add", "-q", "-b", "feat-two", str(self.two))
        git(self.main, "worktree", "add", "-q", "--detach", str(self.loose))
        write(self.one / "a.txt", "one\n")
        git(self.one, "add", "a.txt")
        write(self.two / "a.txt", "two\n")
        write(self.two / "n.txt", "new\n")
        git(self.two, "add", "a.txt", "n.txt")
        write(self.two / "b.txt", "unstaged\n")
        write(self.loose / "d.txt", "d\n")
        git(self.loose, "add", "d.txt")
        git(self.loose, "commit", "-q", "-m", "detached work\n\nUnit: loose-unit", when=THIRD)

    def conflict(self):
        """A worktree stopped mid-merge: its branch and main changed b.txt differently."""
        self.merging = self.root / "merging"
        git(self.main, "worktree", "add", "-q", "-b", "feat-merge", str(self.merging), "main~1")
        write(self.merging / "b.txt", "theirs\n")
        git(self.merging, "commit", "-q", "-am", "diverge")
        git(self.merging, "merge", "-q", "main", check=False)

    def refs(self):
        """A commit on a branch no worktree has out, and one only in a remote-tracking ref (fetched for real)."""
        sha = git(self.main, "commit-tree", git(self.main, "rev-parse", "main^{tree}"), "-p", "main", "-m", "alone\n\nUnit: branch-unit")
        git(self.main, "branch", "solo", sha)
        upstream = self.root / "upstream"
        git(self.root, "clone", "-q", str(self.main), str(upstream))
        git(upstream, "switch", "-q", "-c", "goal/x")
        write(upstream / "r.txt", "r\n")
        git(upstream, "add", "r.txt")
        git(upstream, "commit", "-q", "-m", "remote work\n\nUnit: remote-unit")
        git(self.main, "remote", "add", "origin", str(upstream))
        git(self.main, "fetch", "-q", "origin")
        assert "goal/x" not in git(self.main, "branch").split()


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return World(tmp_path_factory.mktemp("world"))


@pytest.fixture
def fresh(tmp_path):
    return World(tmp_path)


def read(repo, capsys, *extra):
    code = tap.run(["--repo", str(repo), *extra])
    out, err = capsys.readouterr()
    records = {}
    for line in out.splitlines():
        m = json.loads(line)
        if m["type"] == "RECORD":
            records.setdefault(m["stream"], []).append(m["record"])
    return code, records, out, err


def schema_keys(repo, capsys):
    tap.run(["--repo", str(repo)])
    out = capsys.readouterr().out
    return {m["stream"]: m["key_properties"] for m in map(json.loads, out.splitlines()) if m["type"] == "SCHEMA"}


def worktrees(repo, capsys):
    return {Path(r["path"]).name: r for r in read(repo, capsys)[1]["worktrees"]}


def test_conforms_to_the_kit(world):
    result = assert_tap_conforms([sys.executable, "-m", "loom_tap_git.tap", "--repo", str(world.main)], require_state=False)
    assert {m["stream"] for m in result.messages_of_type("SCHEMA")} == {"worktrees", "commits"}


def test_the_stream_keys_are_pinned(world, capsys):
    assert schema_keys(world.main, capsys) == {"worktrees": ["path"], "commits": ["sha"]}


def test_every_worktree_is_listed(world, capsys):
    found = worktrees(world.main, capsys)
    assert set(found) == {"main", "one", "two", "loose"}
    assert found["main"]["path"] == str(world.main.resolve()) and found["main"]["branch"] == "main"
    assert (found["one"]["branch"], found["two"]["branch"]) == ("feat-one", "feat-two")
    assert found["one"]["head"] == git(world.one, "rev-parse", "HEAD")


def test_a_linked_worktree_reads_the_same(world, capsys):
    assert worktrees(world.one, capsys) == worktrees(world.main, capsys)


def test_detached_head_is_reported(world, capsys):
    loose = worktrees(world.main, capsys)["loose"]
    assert (loose["branch"], loose["detached"], loose["dirty"]) == (None, True, False)
    assert loose["head"] == git(world.loose, "rev-parse", "HEAD") and loose["head"] != git(world.main, "rev-parse", "HEAD")


def test_clean_and_dirty(world, capsys):
    found = worktrees(world.main, capsys)
    assert [found[n]["dirty"] for n in ("main", "one", "two", "loose")] == [False, True, True, False]


def test_two_worktrees_staging_one_file(world, capsys):
    found = worktrees(world.main, capsys)
    assert found["one"]["staged"] == [{"path": "a.txt", "status": "M"}]
    assert {s["path"]: s["status"] for s in found["two"]["staged"]} == {"a.txt": "M", "n.txt": "A"}
    assert found["main"]["staged"] == [] and found["loose"]["staged"] == []


def test_index_tree_is_what_a_commit_holds(fresh, capsys):
    before = worktrees(fresh.main, capsys)
    git(fresh.one, "commit", "-q", "-m", "x")
    git(fresh.two, "commit", "-q", "-m", "y")
    for name in ("one", "two"):
        assert before[name]["index_tree"] == git(getattr(fresh, name), "rev-parse", "HEAD^{tree}")
    assert before["main"]["index_tree"] == git(fresh.main, "rev-parse", "HEAD^{tree}")
    assert before["one"]["index_tree"] != before["two"]["index_tree"] != before["main"]["index_tree"]


def test_untracked_file_makes_it_dirty(fresh, capsys):
    write(fresh.main / "scratch.txt", "x\n")
    main = worktrees(fresh.main, capsys)["main"]
    assert main["dirty"] is True and main["staged"] == []


def test_staging_moves_updated_at(fresh, capsys):
    before = worktrees(fresh.main, capsys)["main"]["updated_at"]
    write(fresh.main / "a.txt", "changed\n")
    git(fresh.main, "add", "a.txt")
    after = worktrees(fresh.main, capsys)["main"]
    assert after["updated_at"] > before and after["staged"] == [{"path": "a.txt", "status": "M"}]


def test_a_folder_that_is_gone_is_prunable(fresh, capsys):
    shutil.rmtree(fresh.one)
    one = worktrees(fresh.main, capsys)["one"]
    assert (one["prunable"], one["dirty"], one["staged"], one["index_tree"]) == (True, None, [], None)


def test_commits_carry_their_trailers(world, capsys):
    commits = read(world.main, capsys)[1]["commits"]
    unit = next(c for c in commits if c["trailers"].get("Unit") == ["connectors-2-adapters"])
    assert unit["trailers"] == {"Unit": ["connectors-2-adapters"], "Suite": ["12 passed"],
                                "Mutation": ["broke x; test_y failed"], "Ruling": ["one", "two"]}
    assert unit["sha"] == git(world.main, "rev-parse", "main") and unit["subject"] == "second commit"
    assert unit["tree"] == git(world.main, "rev-parse", "main^{tree}")
    assert unit["parents"] == [git(world.main, "rev-parse", "main~1")]
    assert (unit["authored_at"], unit["committed_at"]) == ("2026-10-02T10:00:00.000000Z",) * 2


def test_a_commit_on_no_branch_is_found(world, capsys):
    commits = read(world.main, capsys)[1]["commits"]
    assert [c["sha"] for c in commits if c["trailers"].get("Unit") == ["loose-unit"]] == [git(world.loose, "rev-parse", "HEAD")]
    assert len({c["sha"] for c in commits}) == len(commits) == 3


def test_limit_bounds_the_commits(world, capsys):
    commits = read(world.main, capsys, "--limit", "1")[1]["commits"]
    assert [c["trailers"]["Unit"] for c in commits] == [["loose-unit"]]


def test_a_reread_emits_the_same_keys(world, capsys):
    first = read(world.main, capsys)[2]
    assert first and read(world.main, capsys)[2] == first


def test_not_a_repository_fails_loudly(tmp_path, capsys):
    code, _, out, err = read(tmp_path, capsys)
    assert code == 1 and out == "" and "git" in err


def test_a_conflicted_worktree_is_reported(fresh, capsys):
    fresh.conflict()
    found = worktrees(fresh.main, capsys)
    merging = found["merging"]
    assert (merging["conflicted"], merging["unmerged"], merging["index_tree"], merging["dirty"]) == (True, ["b.txt"], None, True)
    assert merging["staged"] == [] and merging["branch"] == "feat-merge"
    for name in ("main", "one", "two", "loose"):  # the others read normally
        assert (found[name]["conflicted"], found[name]["unmerged"]) == (False, [])
        assert found[name]["index_tree"]


def test_staged_deletes_and_renames(fresh, capsys):
    git(fresh.main, "rm", "-q", "b.txt")
    git(fresh.main, "mv", "a.txt", "moved.txt")
    assert worktrees(fresh.main, capsys)["main"]["staged"] == [
        {"path": "a.txt", "status": "D"}, {"path": "b.txt", "status": "D"}, {"path": "moved.txt", "status": "A"}]


def test_branch_only_and_remote_only_commits(fresh, capsys):
    fresh.refs()
    commits = read(fresh.main, capsys)[1]["commits"]
    found = {u: c for c in commits for u in c["trailers"].get("Unit", [])}
    assert found["branch-unit"]["sha"] == git(fresh.main, "rev-parse", "solo")
    assert found["remote-unit"]["sha"] == git(fresh.main, "rev-parse", "origin/goal/x")
    assert git(fresh.main, "branch", "--contains", found["remote-unit"]["sha"]) == ""


def test_caller_git_variables_are_ignored(world, tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q", str(tmp_path / "decoy"))
    expected = worktrees(world.main, capsys)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "decoy" / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "decoy"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "decoy" / ".git" / "index"))
    assert worktrees(world.main, capsys) == expected


def snapshot(world):
    """Every file of the repository and its worktrees as (bytes, mtime): refs, indexes, objects, trees."""
    found = {}
    for top in (world.main, world.one, world.two, world.loose):
        for folder, dirs, files in os.walk(top):
            found[folder] = sorted(dirs)
            for name in files:
                p = Path(folder, name)
                found[str(p)] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return found


def test_the_repository_is_left_untouched(fresh, capsys):
    for top in (fresh.main, fresh.one):  # stale stat data: a plain `git status` would rewrite the index
        for name in ("a.txt", "b.txt"):
            os.utime(top / name, (1_700_000_000, 1_700_000_000))
    before = snapshot(fresh)
    assert read(fresh.main, capsys)[0] == 0
    assert snapshot(fresh) == before
    git(fresh.main, "status", "--porcelain")
    git(fresh.one, "status", "--porcelain")
    assert snapshot(fresh) != before, "the setup would not have caught a tap that refreshes the index"
