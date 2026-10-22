"""Reads one git repository: its worktrees, what each has staged, and its commits with their trailers.

Read-only: every git call takes no optional lock, and the index tree is computed on a copy of the
index into a scratch object directory, so refs, indexes, working trees and objects stay as found.
Stateless: the same repository gives the same keys. Arguments `--repo <path>`, `--limit <n>` (1000).
Streams (key in brackets):
- worktrees [path]: path, branch (null when detached), head, detached, prunable, dirty (untracked
  files too), staged ([{path, status}]; a rename reads as a delete and an add), conflicted and
  unmerged (paths; then index_tree is null), index_tree (what a commit of the index would hold),
  updated_at (the index file's mtime). A worktree whose folder is gone has prunable true, the rest null.
- commits [sha]: sha, parents, tree, subject, trailers ({key: [values]}), authored_at, committed_at,
  of every branch, remote branch and detached worktree head, newest first.
Two worktrees staging one file are both reported, so the overlap is visible.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_UNMERGED = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
_NULLABLE_STRING = ["string", "null"]


class TapError(Exception):
    """The read cannot be trusted: exit 1, nothing on stdout."""


def _schema(stream: str, key: list[str], times: list[str], fields: dict[str, Any]) -> dict[str, Any]:
    properties = {name: {"type": kind} for name, kind in fields.items()}
    for name in times:
        properties[name]["format"] = "date-time"
    return {"type": "SCHEMA", "stream": stream, "key_properties": key,
            "schema": {"type": "object", "properties": properties}}


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _git(where: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    """One read of `where`'s repository. No GIT_* variable of the caller reaches it; no optional lock
    (status and diff would refresh the index on disk); no fsmonitor (a global setting would start a
    daemon in the repository)."""
    environ = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | (env or {})
    argv = ["git", "-C", str(where), "--no-optional-locks", "-c", "core.fsmonitor=false", *args]
    done = subprocess.run(argv, capture_output=True, env=environ)
    if done.returncode:
        raise TapError(f"git {args[0]} failed in {where}: {os.fsdecode(done.stderr).strip()}")
    return done.stdout


def _git_path(where: Path, name: str) -> Path:
    return Path(os.fsdecode(_git(where, "rev-parse", "--path-format=absolute", "--git-path", name)).strip())


def _index_tree(worktree: Path, index: Path) -> str:
    """The tree `git write-tree` would write for the index, computed on a copy with its own object
    directory: write-tree otherwise rewrites the index (cache-tree) and adds objects."""
    with tempfile.TemporaryDirectory() as scratch:
        copy, objects = Path(scratch) / "index", Path(scratch) / "objects"
        if index.exists():
            shutil.copyfile(index, copy)
        objects.mkdir()
        env = {"GIT_INDEX_FILE": str(copy), "GIT_OBJECT_DIRECTORY": str(objects),
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(_git_path(worktree, "objects"))}
        return os.fsdecode(_git(worktree, "write-tree", env=env)).strip()


def _listed(repo: Path) -> list[dict[str, str]]:
    entries, current = [], {}
    for field in os.fsdecode(_git(repo, "worktree", "list", "--porcelain", "-z")).split("\0"):
        if field:
            key, _, value = field.partition(" ")
            current[key] = value
        elif current:
            entries.append(current)
            current = {}
    return entries


def _worktree(entry: dict[str, str]) -> dict[str, Any]:
    path = Path(entry["worktree"])
    record: dict[str, Any] = {
        "path": str(path), "branch": entry.get("branch", "").removeprefix("refs/heads/") or None,
        "head": entry["HEAD"], "detached": "detached" in entry, "prunable": "prunable" in entry,
        "dirty": None, "staged": [], "conflicted": None, "unmerged": [], "index_tree": None,
        "updated_at": None}
    if record["prunable"]:
        return record
    raw = os.fsdecode(_git(path, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal"))
    changes = [(e[:2], e[3:]) for e in raw.split("\0") if e]
    index = _git_path(path, "index")
    unmerged = [p for xy, p in changes if xy in _UNMERGED]
    record |= {
        "dirty": bool(changes), "conflicted": bool(unmerged), "unmerged": unmerged,
        "index_tree": None if unmerged else _index_tree(path, index),
        "staged": [{"path": p, "status": xy[0]} for xy, p in changes if xy[0] not in " ?!" and xy not in _UNMERGED],
        "updated_at": _utc(datetime.fromtimestamp(index.stat().st_mtime, timezone.utc)) if index.exists() else None}
    return record


def _commits(repo: Path, limit: int, detached: list[str]) -> list[dict[str, Any]]:
    fmt = "%H%x1f%P%x1f%T%x1f%aI%x1f%cI%x1f%s%x1f%(trailers:only,unfold)"
    out = _git(repo, "log", "-z", "--no-show-signature", f"--max-count={limit}", f"--format={fmt}",
               "--branches", "--remotes", *detached, "--")
    found = []
    for entry in os.fsdecode(out).split("\0"):
        if not entry:
            continue
        sha, parents, tree, authored, committed, subject, text = entry.split("\x1f", 6)
        trailers: dict[str, list[str]] = {}
        for line in text.splitlines():
            key, _, value = line.partition(":")
            trailers.setdefault(key.strip(), []).append(value.strip())
        found.append({"sha": sha, "parents": parents.split(), "tree": tree, "subject": subject, "trailers": trailers,
                      "authored_at": _utc(datetime.fromisoformat(authored)),
                      "committed_at": _utc(datetime.fromisoformat(committed))})
    return found


def collect(repo: Path, limit: int) -> list[dict[str, Any]]:
    worktrees = [_worktree(e) for e in _listed(repo) if "bare" not in e]
    heads = [w["head"] for w in worktrees if w["detached"]]
    commits = _commits(repo, limit, heads)
    wt_fields = {"path": "string", "branch": _NULLABLE_STRING, "head": "string", "detached": "boolean",
                 "prunable": "boolean", "dirty": ["boolean", "null"], "staged": "array",
                 "conflicted": ["boolean", "null"], "unmerged": "array", "index_tree": _NULLABLE_STRING,
                 "updated_at": _NULLABLE_STRING}
    commit_fields = {"sha": "string", "parents": "array", "tree": "string", "subject": "string", "trailers": "object",
                     "authored_at": "string", "committed_at": "string"}
    return [_schema("worktrees", ["path"], ["updated_at"], wt_fields),
            _schema("commits", ["sha"], ["authored_at", "committed_at"], commit_fields),
            *({"type": "RECORD", "stream": "worktrees", "record": w} for w in worktrees),
            *({"type": "RECORD", "stream": "commits", "record": c} for c in commits)]


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loom-tap-git")
    parser.add_argument("--repo", required=True, type=Path, help="the repository (any of its worktrees)")
    parser.add_argument("--limit", type=int, default=1000, help="the most commits to read")
    args = parser.parse_args(argv)
    try:
        messages = collect(args.repo, args.limit)
    except (TapError, OSError) as exc:
        print(f"loom-tap-git: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write("".join(json.dumps(m) + "\n" for m in messages))
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
