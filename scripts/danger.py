#!/usr/bin/env python3
"""What is reviewed and what the maintainer decides (module-routine.md, Landing): from what the diff touches.

`outcome` prints the harm and authority lines, each hold, each flag and, when the header's type says no code over a diff
that adds some, the sentence that refuses it. CLASSES is the one place the paths of each class are read from. A hold is a
decision question for the maintainer, one plain sentence to answer yes or no; a flag calls one blind review of that change
(the routine lists both). A type cannot hide new code: a docs, test or chore header over a diff that adds a source file or
a top-level Python definition is refused. Harm is the one number, an estimate: the fitted chance a later fix traces back
(frozen weights in scripts/danger-fit.json over contracts/config, recent churn, the feat label, mutation_unproven; churn
joins local history with archived code-index commits, and a missing database refuses). With history=false harm is not computed;
a non-executable diff has the frozen noncode rate. Run: uv run --offline --no-project --python '>=3.11' python scripts/danger.py outcome ...
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tomllib
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path

import kinds

FEATURES = ("contracts_or_config", "churn", "feature", "mutation_unproven")
SCHEMA_PATHS = ("src/loom/contracts/", "src/loom/config/")  # harm's contracts_or_config signal
MUTATIONS = ("killed", "survived", "none")  # the Outcome line's `mutation=` values
FIT_ENV = "DANGER_FIT"  # tests substitute a fit, as the doors' GH and UV
_FIT_KEYS = ("features", "weights", "intercept", "line", "churn", "noncode", "history")
_MAX_REASONS = 4


class FitError(Exception):
    """The frozen fit file is missing or malformed; restore its reviewed copy."""


# --- the classes: what a change touches decides -----------------------------------------------------------

# The one table. A trailing `/` is a subtree, `top/**/name*` is a file anywhere under `top/` whose own name matches, a `*` elsewhere
# matches as a shell pattern (it crosses `/`), anything else is that exact path. A path is read as spelled in the diff, folded to one
# case and one Unicode form: the maintainer's disk does not tell Docs/ from docs/, so neither does this. Decision text (read by its
# words and structure) and credentials (by path where a path can say it; the patterns that read an added line are the extras) ask the
# maintainer (c, e); how we work asks by its PROSE (b) and calls a review for the rest; so do the schema, dependencies and `sensitive`;
# every other path lands on its tests. How we work includes the files that decide what the suite runs and how a diff is read: a
# `conftest.py` anywhere, `pytest.ini`, `tox.ini`, `setup.cfg`, `.gitattributes`, and a pyproject.toml beyond its dependencies
# (`manifests_beyond`). The gate test files are the tests that name a script or a hook or carry the `tooling` marker, and their helpers
# the files they import from tests/ (test_every_gate_test_is_classed fails for one missing here).
CLASSES = {
    "schema": ("src/loom/contracts/",),
    "how we work": (
        "docs/protocols/", ".githooks/", ".claude/", ".mcp.json", ".github/", "scripts/", "CLAUDE.md", "kinds.toml", "tests/budget.py",
        "tests/doors.py", "tests/tooling.py", "conftest.py", "*/conftest.py", "pytest.ini", "*/pytest.ini", "tox.ini", "*/tox.ini", "setup.cfg",
        "*/setup.cfg", ".gitattributes", "*/.gitattributes", "tests/test_agent_hooks.py", "tests/test_citation_check.py", "tests/test_danger.py",
        "tests/test_danger_calibrate.py", "tests/test_deploy_doc.py", "tests/test_gh_shim.py", "tests/test_goal_docs.py", "tests/test_goal_stop.py",
        "tests/test_govlog.py", "tests/test_govlog_record.py", "tests/test_govloop.py", "tests/test_hooks.py", "tests/test_kinds.py",
        "tests/test_path_guard.py", "tests/test_pr_doors.py", "tests/test_pr_land.py", "tests/test_pr_land_suite.py",
        "tests/test_pr_open.py", "tests/test_schema_doc.py", "tests/test_setup_hooks.py", "tests/test_suite_gates.py", "tests/test_test_names.py",
        "tests/test_tooling_map.py", "tests/test_tracker_contract.py", "tests/test_tracker_guard.py", "tests/test_worktrees.py",
    ),
    "decision text": ("docs/decisions/", "DESIGN.md", "connectors/CLAUDE.md", "connectors/adapters/CHARTER.md",
                      "connectors/providers/CHARTER.md"),
    "dependencies": ("pyproject.toml", "*/pyproject.toml", "uv.lock", "*/uv.lock"),
    "credentials": (
        "src/loom/secrets/", "*.entitlements", "*.pbxproj", "*.xcconfig", "*.xcodeproj/*", "*.mobileprovision",
        "connectors/**/auth*", "connectors/**/oauth*", "connectors/**/token*",
    ),
    "sensitive": (
        "src/loom/safety/", "src/loom/storage/", "src/loom/audit/", "src/loom/memory/", "src/loom/config/",
        "connectors/providers/apple-fm/native/",
        "connectors/adapters/gmail/src/loom_adapter_gmail/adapter.py",
        "connectors/adapters/gmail/src/loom_adapter_gmail/errors.py",
    ),
}
# The prose of how we work (hold b); any other path of the class is referee code, which calls a review.
PROSE = ("docs/protocols/", "CLAUDE.md", ".claude/agents/*.md")
LETTERS = {"how we work": "b", "decision text": "c", "credentials": "e"}
GATE_TESTS = tuple(p for p in CLASSES["how we work"] if p.startswith("tests/test_"))
# The types that may carry code. Any other type is read by the kinds of what it touches: docs touches prose only, test
# touches tests and their data only, chore (and any type not listed) touches no code (kinds.toml's kinds decide).
CODE_TYPES = ("feat", "fix", "refactor", "perf", "build", "revert", "init")
TYPE_ROLES = {"docs": ("prose",), "test": ("test",)}
NO_CODE_ROLES = ("prose", "test", "generated")
_MAY_TOUCH = {"docs": "prose", "test": "a test or its data"}


def _fold(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _matches(path: str, pattern: str) -> bool:
    path, pattern = _fold(path), _fold(pattern)
    if pattern.endswith("/"):  # the directory itself, replaced by a file or a link, is a change to it too
        return path.startswith(pattern) or path == pattern[:-1]
    if "/**/" in pattern:
        top, _, name = pattern.partition("/**/")
        return path.startswith(top + "/") and fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], name)
    return fnmatch.fnmatchcase(path, pattern) if "*" in pattern else path == pattern


def touches(path: str) -> list[str]:
    """The classes of `CLASSES` a path belongs to, in table order."""
    return [name for name, patterns in CLASSES.items() if any(_matches(path, p) for p in patterns)]


def work_paths(paths: Collection[str], beyond: Collection[str] = ()) -> tuple[list[str], list[str]]:
    """The paths of how we work among `paths`, as (its prose, its referee code); `beyond` (`manifests_beyond`) is code too."""
    mine = [p for p in paths if "how we work" in touches(p) or p in beyond]
    prose = [p for p in mine if any(_matches(p, pattern) for pattern in PROSE)]
    return prose, [p for p in mine if p not in prose]


# --- git -------------------------------------------------------------------------------


def _text(raw: bytes) -> str:
    """Bytes as text with nothing lost: a byte that is not UTF-8 stays a lone surrogate (a path read back out of it names
    the same file) and a carriage return stays one (subprocess's text mode would turn CRLF into LF, hiding the change)."""
    return raw.decode("utf-8", "surrogateescape")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {_text(done.stderr).strip()}")
    return _text(done.stdout)


def blob(repo: Path, rev: str, path: str) -> str:
    """The text of `path` at `rev`; a path the diff names exists there, so one that cannot be read refuses rather than reading as empty."""
    done = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True)
    if done.returncode:
        raise RuntimeError(f"cannot read {_label(path)} at {rev}: {_text(done.stderr).strip()}")
    return _text(done.stdout)


def changes(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """(status, path) per changed file; a rename reads as a delete and an add."""
    parts = git(repo, "diff", "--raw", "-z", "--no-renames", base, head).split("\0")
    return [(m[-1], parts[i + 1]) for i in range(0, len(parts) - 1, 2) if (m := parts[i].split())]


def added_lines(repo: Path, base: str, head: str, path: str) -> list[str]:
    """The lines the diff adds to one path, asked for by its literal name: a path git would quote (a quote, a tab,
    a backslash) is read like any other."""
    found, in_hunk = [], False
    # --text: a `.gitattributes` saying -diff or binary, or a NUL byte, must not turn the added lines into "Binary files differ".
    for line in git(repo, "--literal-pathspecs", "diff", "--text", "--no-ext-diff", "--no-textconv", "--no-renames", "-U0",
                    "--no-color", base, head, "--", path).split("\n"):
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            found.append(line[1:])
    return found


# --- authority: does the diff change a decision? ------------------------------------------


_RULE_START = re.compile(r"(?: {0,3})(?:\d+[.)]|[-*+])(?:\s|$)")
_HEADING = re.compile(r"(?: {0,3})#{1,6}(?:\s|$)")
_FENCE = re.compile(r"(?: {0,3})(?:```|~~~)")
_UNDERLINE = re.compile(r"(?: {0,3})(?:=+|-+)\s*$")


def _shape(text: str) -> list[tuple[str, str | int]]:
    """Decision text as its words and the structure that gives them force: where a paragraph, a numbered rule or a list
    item starts, a heading, a block quote, a table row, a code block (fenced, or indented after a blank line, each of
    its lines) and the carriage returns. Texts that differ only in where a paragraph wraps read the same; joining rule 2
    onto rule 1, demoting a heading, indenting a sentence into code or changing the line endings do not."""
    found: list[tuple[str, str | int]] = []
    fenced, blank, code = False, True, False
    for line in text.split("\n"):
        body = line.rstrip("\r")
        if _FENCE.match(body):
            fenced = not fenced
            found.append(("fence", ""))
        elif fenced:
            found.append(("code", ""))
        elif not body.strip():
            code = False
            if found and found[-1][0] != "break":
                found.append(("break", ""))
        else:
            code = body.startswith(("    ", "\t")) and (blank or code)
            marks = [("code", code), ("heading", _HEADING.match(body)), ("item", _RULE_START.match(body)),
                     ("block", body.lstrip().startswith((">", "|"))), ("underline", _UNDERLINE.match(body) and not blank)]
            found += [(kind, "") for kind, hit in marks if hit][:1]
        found += [("word", word) for word in body.split()]
        blank = not body.strip()
    while found and found[-1][0] == "break":
        found.pop()
    return [*found, ("carriage returns", text.count("\r"))]


def _label(path: str) -> str:
    return path if path.isprintable() else repr(path)


def _sides(repo: Path, base: str, head: str, status: str, path: str) -> tuple[str, str]:
    """The text of `path` before and after; a side the status says is not there is empty."""
    return ("" if status == "A" else blob(repo, base, path), "" if status == "D" else blob(repo, head, path))


def rules(repo: Path, base: str, head: str) -> list[str]:
    """Hold c, a sentence each: a changed word or structure of the decision text (a rewrap changes none)."""
    found = []
    for status, path in changes(repo, base, head):
        if "decision text" in touches(path):
            old, new = _sides(repo, base, head, status, path)
            if _shape(old) != _shape(new):
                adr = re.match(r"docs/decisions/(\d{4})-", _fold(path))
                found.append(f"changes the decision text of {f'ADR {adr[1]}' if adr else _label(path)}")
    return found


def is_test(manifest: kinds.Manifest, path: str) -> bool:
    """A test path as the repo counts it: the `test` kind of kinds.toml, not any directory named tests."""
    try:
        return manifest.kind("test").matches(path)
    except StopIteration:
        raise kinds.ManifestError("kinds.toml has no `test` kind") from None


def _definitions(text: str, path: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as exc:  # a NUL byte or a byte that is not UTF-8 is a ValueError before Python 3.12
        raise RuntimeError(f"cannot check definitions in {_label(path)}: {exc}") from exc
    return {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


def moves(repo: Path, base: str, head: str) -> list[tuple[str, str, str, bool]]:
    """(status, path, old path, moved unchanged) per changed file, a rename kept as one: the old path is the path
    unless it moved, and a move is unchanged when git reads it at 100% similarity."""
    parts = git(repo, "diff", "--raw", "-z", "-M", base, head).split("\0")
    found, i = [], 0
    while i < len(parts) - 1 and parts[i].startswith(":"):
        token = parts[i].split()[-1]
        if token[0] in "RC":
            found.append((token[0], parts[i + 2], parts[i + 1], token[1:] == "100"))
            i += 3
        else:
            found.append((token[0], parts[i + 1], parts[i + 1], False))
            i += 2
    return found


def added_code(repo: Path, base: str, head: str, manifest: kinds.Manifest) -> list[str]:
    """What the diff adds as source code: a new executable file outside tests (a rename adds none), or a new top-level
    definition in a Python file that is no test. Prose, tests, generated files and fixtures are no code by their kind
    (`code = false`). This is harm's `feature` signal: read from the diff, never from the header."""
    found = []
    for status, path, old, _ in moves(repo, base, head):
        if role(manifest, path) != "code":
            continue
        if status == "A":
            found.append(f"{_label(path)}: a new file")
        elif status in "MR" and path.endswith(".py"):
            if added := _definitions(blob(repo, head, path), path) - _definitions(blob(repo, base, old), old):
                found.append(f"{_label(path)}: new definitions {', '.join(sorted(added))}")
    return found


def touched(repo: Path, base: str, head: str, manifest: kinds.Manifest) -> dict[str, str]:
    """{path: role} for each path the diff changes, by the kinds of kinds.toml. A rename that changes nothing of the
    file touches nothing unless it moves the file from one role to another."""
    found = {}
    for _, path, old, unchanged in moves(repo, base, head):
        roles = {old: role(manifest, old), path: role(manifest, path)}
        if not (unchanged and len(set(roles.values())) == 1):
            found.update(roles)
    return found


def contradiction(subject: str, roles: dict[str, str]) -> str | None:
    """The sentence that refuses a header the diff contradicts: a docs header over a path that is not prose, a test header
    over a path that is not a test or its data, any other type outside CODE_TYPES over code. The type is what the PR's
    reader sees, so it cannot be spelled to hide code: the PR door refuses it first, and the landing door again."""
    typed = re.match(r"([a-z][a-z0-9-]*)(?:\([^)]*\))?:", subject)
    if not typed or typed[1] in CODE_TYPES:
        return None
    allowed = TYPE_ROLES.get(typed[1], NO_CODE_ROLES)
    wrong = [_label(path) for path, kind in roles.items() if kind not in allowed]
    if not wrong:
        return None
    may = _MAY_TOUCH.get(typed[1], "prose, a test or a generated file")
    return (f"the header says {typed[1]}, but the diff touches {_list(sorted(wrong), 2)}; {typed[1]} may touch only {may}, "
            f"and a diff that touches code is one of {', '.join(CODE_TYPES)}")


# --- harm: how likely is a later fix to trace back here? -------------------------------------


def role(manifest: kinds.Manifest, path: str) -> str:
    """What kind of change a path is, by the kinds of kinds.toml: `prose` (a kind budgeted in words), `test` (a test or its data: `code = false`),
    `generated` (`code = false` and regenerated or checked) or `code`. A path no kind holds (removed since) is code unless it is a Markdown file."""
    found = manifest.kinds_of(path)
    if len(found) != 1:
        return "prose" if path.endswith(".md") else "code"
    kind = found[0]
    if kind.unit == "words" and (kind.per_file is not None or kind.total is not None):
        return "prose"
    if kind.code:
        return "code"
    return "generated" if kind.regenerate or kind.check else "test"


@contextmanager
def index_db(path: Path | None = None):
    """Read the code index without creating a missing file or requiring its vector extension."""
    path = path or Path(os.environ.get("LOOM_CODE_INDEX_DB") or Path.home() / ".local/share/loom-code-index/code-index.db").expanduser()
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = 1")
            yield conn
    except sqlite3.Error as exc:
        raise RuntimeError(f"code-index database {path} cannot be read: {exc}") from exc


def recent_sets(repo: Path, history: str, window: int, manifest: kinds.Manifest) -> list[set[str]]:
    """Last non-root, non-merge commits across local and archived history, deduplicated by SHA."""
    raw = git(repo, "log", f"-{window}", "--no-merges", "--no-renames", "--name-only", "-z", "--format=%x01%H%x02%ct%x02%P", history)
    commits, local = {}, set()
    for block in raw.split("\x01")[1:]:
        header, _, names = block.partition("\0")
        sha, timestamp, parents = header.split("\x02")
        local.add(sha)
        if parents.strip():
            commits[sha] = (int(timestamp), {n for n in names.removeprefix("\n").split("\0") if n and role(manifest, n) == "code"})
    with index_db() as conn:
        rows = conn.execute("""WITH recent AS (
            SELECT c.source_id, c.sha, unixepoch(c.committed_at) AS timestamp, c.rowid AS sequence
            FROM git_commit c JOIN source s ON s.id=c.source_id
            WHERE s.role='archive' AND c.parent_count=1 ORDER BY timestamp DESC, sequence LIMIT ?)
            SELECT c.sha, c.timestamp, f.path FROM recent c
            LEFT JOIN commit_file f ON f.source_id=c.source_id AND f.sha=c.sha
            ORDER BY c.timestamp DESC, c.sequence""", (window,))
        for row in rows:
            if row["sha"] in local:
                continue
            if row["timestamp"] is None:
                raise RuntimeError(f"archive commit {row['sha']} has no valid timestamp")
            paths = commits.setdefault(row["sha"], (row["timestamp"], set()))[1]
            if row["path"] and role(manifest, row["path"]) == "code":
                paths.add(row["path"])
    newest = sorted(commits, key=lambda sha: commits[sha][0], reverse=True)[:window]
    return [commits[sha][1] for sha in newest]


def features(manifest: kinds.Manifest, paths: Sequence[str], new_code: bool, window: Sequence[Collection[str]],
             mutation: str | None, churn: dict[str, int]) -> tuple[dict[str, int], bool]:
    """The four signals, and whether the change touches any executable file; `new_code` (`added_code`) is read from the diff, never the header."""
    code = [p for p in paths if role(manifest, p) == "code"]
    hot = any(sum(p in recent for recent in window) >= churn["min"] for p in code)
    x = {"contracts_or_config": int(any(p.startswith(SCHEMA_PATHS) for p in paths)), "churn": int(hot), "feature": int(new_code),
         "mutation_unproven": int(mutation in ("survived", "none"))}
    return x, bool(code)


def probability(fit: dict, x: dict[str, int]) -> float:
    z = fit["intercept"] + sum(fit["weights"][name] * x[name] for name in FEATURES)
    return 1 / (1 + math.exp(-z))


def default_fit_path() -> Path:
    return Path(os.environ.get(FIT_ENV) or Path(__file__).with_name("danger-fit.json"))


def load_fit(path: Path) -> dict:
    hint = "restore the reviewed frozen fit; it must never be refitted"
    try:
        fit = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FitError(f"{path}: cannot be read ({exc}); {hint}") from exc
    if not isinstance(fit, dict):
        raise FitError(f"{path}: not a fit object; {hint}")
    missing = [k for k in _FIT_KEYS if k not in fit]
    if missing or fit["features"] != list(FEATURES) or not isinstance(fit["weights"], dict) or set(fit["weights"]) != set(FEATURES):
        raise FitError(f"{path}: not the fit this script reads (missing {missing or 'nothing'}, features {fit.get('features')}); {hint}")
    try:
        n, hit = fit["noncode"]
        valid = all(type(x) in (int, float) and math.isfinite(x) for x in [fit["intercept"], fit["line"], *fit["weights"].values()])
        valid = valid and type(fit["history"]) is bool and 0 <= fit["line"] <= 1 and type(n) is int and type(hit) is int and 0 <= hit <= n
        valid = valid and all(type(fit["churn"][k]) is int and fit["churn"][k] > 0 for k in ("window", "min"))
    except (TypeError, ValueError, KeyError):
        valid = False
    if not valid:
        raise FitError(f"{path}: invalid frozen fit values; {hint}")
    return fit


def assess(repo: Path, base: str, head: str, history: str, fit: dict, mutation: str | None = None, manifest: kinds.Manifest | None = None) -> dict:
    """`head` is a commit or a tree (pr-open reads the index before it commits)."""
    manifest = manifest or kinds.load_manifest(kinds.default_manifest_path())
    paths = [path for _, path, *_ in changes(repo, base, head)]
    window = recent_sets(repo, history, fit["churn"]["window"], manifest) if fit["history"] else []
    x, executable = features(manifest, paths, bool(added_code(repo, base, head, manifest)), window, mutation, fit["churn"])
    if not fit["history"]:
        p, note = None, "history=false; the holds and flags alone decide"
    elif executable:
        p = probability(fit, x)
        note = " ".join(f"{name}={x[name]}" for name in FEATURES)
    else:
        seen, implicated = fit["noncode"]
        p = implicated / seen if seen else 0.0
        note = "no executable file changed: the rate of such commits in the fit"
    reasons = rules(repo, base, head)
    shown = "; ".join(reasons[:_MAX_REASONS]) + (f" (+{len(reasons) - _MAX_REASONS} more)" if len(reasons) > _MAX_REASONS else "")
    authority_line = f"Authority: present, the diff changes a decision: {shown}" if reasons else "Authority: none (no decision text changed)"
    return {
        "authority": reasons, "authority_line": authority_line, "harm": round(p, 4) if p is not None else None,
        "line": fit["line"], "over": p is not None and p > fit["line"], "inputs": x, "executable": executable,
        "harm_line": f"Harm estimate: not computed ({note}; scripts/danger-fit.json)" if p is None else
        f"Harm estimate: {p:.1%} against a line of {fit['line']:.1%} ({note}; scripts/danger-fit.json)",
    }


# --- what the diff says: gate numbers, hosts, stores, scopes, dependencies, test cases ---------------------------------

# The numbers whose rise loosens a gate, by file, each in the plain words a hold says ("raises the most checklist lines one unit may cover
# from 8 to 20"), never as the constant (a `|` ends the words and starts the unit after a number); kinds.toml is read whole (`_says`).
# tests/test_danger.py checks that each name is still set where listed and that no number lacks its words.
CAPS = {
    "scripts/pr_door.py": {"MAX_BODY_EDITS": "the most edits of a pull request description"},
    "scripts/pr_land.py": {"MAX_DECISION_WORDS": "the most words in a decision for the maintainer",
                           "CPU_FLAG_PERCENT": "the budget share at which a test group is listed|%"},
    "scripts/pr_open.py": {"MAX_COVERS": "the most checklist lines one unit may cover", "MAX_RULINGS": "the most rulings one unit may carry",
                           "MAX_RULING": "the most characters in a ruling", "MAX_COVER": "the most characters in a covered line",
                           "MAX_WRITTEN_WORDS": "the most words in a unit's written parts", "MAX_SUITE": "the most characters in a suite line",
                           "MAX_MUTATION": "the most characters in a mutation line", "MAX_COMMIT_WORDS": "the most words in a unit's commit message",
                           "MAX_SLUG": "the most characters in a goal branch name"},
    "scripts/tracker.py": {"MAX_TITLE": "the most characters in an issue title", "MAX_WORDS": "the most words in a goal issue",
                           "MAX_EDITS": "the most edits of a goal issue", "MAX_MILESTONE_WORDS": "the most words in a milestone",
                           "MAX_OPEN_MILESTONES": "the most milestones open at once", "MAX_OPEN_GOALS": "the most goals open at once"},
    ".githooks/commit-msg": {"_MAX_BODY_WORDS": "the most words in a commit message body"},
    "scripts/govloop.py": {"BOUNCES": "the bounces of one unit that trip the efficiency check",
                           "SAME_SIGNATURE": "the repeats of one failure that trip it", "DRY_RUNS": "the runs landing no line that trip it",
                           "COST_FACTOR": "the times the usual cost per line a unit may reach", "BASELINE": "the finished units the cost check needs",
                           "LIMITS['five-hour']": "the five-hour share that pauses a run|%", "CHAIN": "the stop-hook continuations in a row",
                           "LIMITS['weekly']": "the weekly share that pauses a run|%", "FRESH.minutes": "the silence after which a unit is lost| min",
                           "LIMITS['context']": "the context share that pauses a run|%"},
    "tests/budget.py": {"CPU_SECONDS[PRODUCT]": "the product budget| s", "CPU_SECONDS[TOOLING]": "the tooling budget| s",
                        "MIN_ITEMS": "the fewest tests of a group its budget judges"},
    "kinds.toml": {"memory.index_max_lines": "the most lines in the memory index", "memory.file_max_words": "the most words in a memory file",
                   "memory.index_max_line_chars": "the most characters in a memory index line"},
}
# The numbers whose fall loosens one: a minimum.
MINS = {"scripts/tracker.py": {"WHY_MIN": "the fewest characters in a goal's Why section"}}
# A kind of kinds.toml is "<name> file" unless named here; WAYS reads each of its numbers: `kind.adr.per_file` is "the word limit of one ADR".
KINDS = {"adr": "ADR", "adr-guide": "ADR guide", "claude-md": "CLAUDE.md file", "mcp-config": "MCP config file", "readme": "README",
         "tool": "script or hook file", "goals": "goal file", "agent": "agent definition", "deploy": "deployment file",
         "bundle": "example bundle", "fixture": "test fixture"}
WAYS = {"per_file": "the {u} limit of one {n}", "total": "the {u} limit of all {n}s together",
        "docstring_lines": "the most lines in the module docstring of one {n}", "test_name_max": "the most characters in a test's name"}
# The check reads URLs: a host named without a scheme (a bare `evil.io`, a `host:port`) is not read, a named limit.
_HOST = re.compile(r"\b[a-z][a-z0-9+.-]*://(?:[^/\s@'\"]+@)?([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])", re.I)
_LOCAL = re.compile(r"^(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\]|.*\.(localhost|test|invalid)|example\.(com|net|org))$", re.I)
_DESTRUCTIVE = re.compile(r"\bDROP\s+(?:TABLE|COLUMN|INDEX|VIEW|TRIGGER)\b|\bDELETE\s+FROM\b|\bALTER\s+TABLE\b[^;]{0,200}?\bDROP\b"
                          r"|\bTRUNCATE\b(?:\s+TABLE\b|\s+(?=\w))", re.I)
_SQL_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
# What reads as a scope or a signing setting in an added line, beside the paths that say it (CLASSES["credentials"]).
_CREDENTIAL = re.compile(
    r"googleapis\.com/auth/|mail\.google\.com/|CODE_SIGN_|DEVELOPMENT_TEAM|PROVISIONING_PROFILE"
    r"|graph\.microsoft\.com/|outlook\.office(?:365)?\.com/|\boffline_access\b"
    r"|\b(?:Mail|Calendars|Contacts|Files|User|Directory)\.(?:Read|ReadWrite|Send)(?:\.[A-Za-z]+)?\b")
DEFAULT_REGISTRY = "https://pypi.org/simple"  # a locked package from anywhere else is named in the dependency flag
_CITATION = re.compile(r"\bADR[ -]?\d{4}(?: ?§ ?\d+)?")
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _list(items: Sequence[str], shown: int = 3) -> str:
    return ", ".join(items[:shown]) + (f" and {len(items) - shown} more" if len(items) > shown else "")


def _known(repo: Path, base: str, host: str) -> bool:
    """Is `host` named as a whole host in the tree at `base`? A longer or shorter host that holds its letters is not it
    (`ithub.com` is not `github.com`, nor `github.com.evil.org`; a sentence's closing dot is not part of a host)."""
    done = subprocess.run(["git", "-C", str(repo), "grep", "-h", "-i", "-a", "-F", "-e", host, base], capture_output=True)
    whole = re.compile(rf"(?<![A-Za-z0-9.-]){re.escape(host)}(?![A-Za-z0-9-]|\.[A-Za-z0-9])", re.I)
    return done.returncode == 0 and any(whole.search(line) for line in _text(done.stdout).splitlines())


def _destructive(lines: Sequence[str]) -> str | None:
    """The first destructive store change the added lines make, read across their line breaks and with the SQL comments taken out (`DELETE` then
    `FROM` on the next line; `DROP/**/TABLE`); the raw text is read too, so a keyword inside a comment still counts."""
    text = "\n".join(lines)
    for candidate in (text, _SQL_COMMENT.sub(" ", text)):
        if found := _DESTRUCTIVE.search(candidate):
            return found[0].strip()
    return None


def _leaves(label: str, node: ast.AST):
    """(label, number) for each number a constant's value sets: a literal, a dict value, a call's argument."""
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        yield label, node.value
    elif isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values):
            yield from _leaves(f"{label}[{ast.unparse(key) if key else '**'}]", value)
    elif isinstance(node, ast.Call):
        for i, arg in enumerate(node.args):
            yield from _leaves(f"{label}({i})", arg)
        for kw in node.keywords:
            yield from _leaves(f"{label}.{kw.arg}", kw.value)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for i, elt in enumerate(node.elts):
            yield from _leaves(f"{label}[{i}]", elt)


def _says(label: str, unit: str) -> str:
    """A kinds.toml number's name in plain words, the unit being its kind's own; a name WAYS does not know stays as spelled."""
    kind, _, key = label.removeprefix("kind.").rpartition(".")
    return WAYS[key].format(u=unit[:-1], n=KINDS.get(kind, f"{kind} file")) if label.startswith("kind.") and key in WAYS else label


def _numbers(path: str, text: str, names: Collection[str]) -> dict[str, float]:
    """The numbers a gate file sets: kinds.toml's every number (named by `_says`), else those of the constants `names` begin
    (`LIMITS['weekly']` begins LIMITS). A file that does not parse sets none, so a cap it held reads as removed."""
    found: dict[str, float] = {}
    names = {re.match(r"\w+", n)[0] for n in names}
    try:
        if path.endswith(".toml"):
            def walk(prefix: str, value: object, unit: str = "words") -> None:
                if isinstance(value, dict):
                    for key, item in value.items():
                        walk(f"{prefix}.{key}" if prefix else key, item, value.get("unit", unit))
                elif type(value) in (int, float):
                    found[_says(prefix, unit)] = value
            walk("", tomllib.loads(text))
        else:
            for node in ast.parse(text).body:
                if not isinstance(node, ast.Assign):
                    continue
                target, value = node.targets[0], node.value
                pairs = [(target.id, value)] if isinstance(target, ast.Name) else (
                    list(zip((t.id for t in target.elts if isinstance(t, ast.Name)), value.elts))
                    if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple) else [])
                for name, item in pairs:
                    if name in names:
                        found.update(_leaves(name, item))
    except (SyntaxError, ValueError):  # tomllib's decode error is a ValueError
        return {}
    return found


def _last(body: list[ast.stmt]) -> dict[str, ast.stmt]:
    """The statement that binds each name last in a body, a def, class, assignment or `del`: only that one runs, so a
    def a later one shadows, rebinds or deletes is lost. Limits, not read: a binding under an `if` or `try`, and a
    `pytest_generate_tests` hook that empties a parametrization."""
    last: dict[str, ast.stmt] = {}
    for stmt in body:
        if isinstance(stmt, (*_DEFS, ast.ClassDef)):
            last[stmt.name] = stmt
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
            targets = stmt.targets if isinstance(stmt, (ast.Assign, ast.Delete)) else [stmt.target]
            last.update({n.id: stmt for t in targets for n in ast.walk(t) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)})
    return last


def _cases(text: str) -> Counter:
    """Every case of a test file as {(name, credit): count}: each function with its parametrize values taken out of its
    decorators (a test, a helper, a fixture), each class with its decorators and the statements of its body that are no
    function (a skip put on the class), and each element of the literal lists those decorators hold or name. A name counts
    as its last binding, so a def that a later def, assignment or `del` replaces is a case lost. The credit stands in for a
    case that is gone: a function's or class's dump without its own name (a rename keeps its body), else name and dump."""
    tree = ast.parse(text)
    lists = {n.targets[0].id: n.value.elts for n in tree.body if isinstance(n, ast.Assign)
             and isinstance(n.targets[0], ast.Name) and isinstance(n.value, (ast.List, ast.Tuple))}
    classes = [c for c in tree.body if isinstance(c, ast.ClassDef)]
    functions: list = []
    cases: Counter = Counter()
    for body in [tree.body, *(c.body for c in classes)]:  # a def the name's last binding replaces is a case lost
        last, defined = _last(body), {n.name for n in body if isinstance(n, _DEFS)}
        functions += [n for n in last.values() if isinstance(n, _DEFS)]
        cases.update((name, (name, ast.dump(n))) for name, n in last.items() if name in defined and not isinstance(n, _DEFS))

    def row(scope: str, node: ast.AST) -> tuple[str, tuple[str, str]]:
        text = " ".join(ast.unparse(node).split())
        return (name := f"{scope}[{text[:40] + '…' * (len(text) > 40)}]"), (name, ast.dump(node))
    named: set[str] = set()
    for fn in functions:
        decorators = []
        for deco in fn.decorator_list:
            if not (isinstance(deco, ast.Call) and ast.unparse(deco.func).endswith("parametrize")):
                decorators.append(deco)
                continue
            values = deco.args[1] if len(deco.args) > 1 else next((k.value for k in deco.keywords if k.arg == "argvalues"), None)
            if values is not None:
                named |= {n.id for n in ast.walk(values) if isinstance(n, ast.Name) and n.id in lists}
            if isinstance(values, (ast.List, ast.Tuple)):
                cases.update(row(fn.name, e) for e in values.elts)
                values = None
            elif isinstance(values, ast.Name) and values.id in lists:
                values = None
            keep = [k for k in deco.keywords if k.arg not in ("ids", "argvalues")]
            decorators.append(ast.Call(deco.func, deco.args[:1] + ([values] if values is not None else []), keep))
        shell = type(fn)(name="_", args=fn.args, body=fn.body, decorator_list=decorators, returns=fn.returns)
        cases[(fn.name, (ast.dump(shell),))] += 1
    for c in classes:
        shell = ast.ClassDef(name="_", bases=c.bases, keywords=c.keywords, decorator_list=c.decorator_list,
                             body=[n for n in c.body if not isinstance(n, _DEFS)] or [ast.Pass()])
        cases[(f"class {c.name}", (ast.dump(shell),))] += 1
    for name in named:
        cases.update(row(name, e) for e in lists[name])
    return cases


def _skips(text: str) -> Counter:
    """The module-level statements that skip tests: a `pytestmark` naming a skip or an xfail, a call of `importorskip`
    or `skip` (`pytest.skip(..., allow_module_level=True)`) and a `__test__ = False`, each as one line of source."""
    found: Counter = Counter()
    for stmt in ast.parse(text).body:
        if isinstance(stmt, (*_DEFS, ast.ClassDef)):
            continue
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call) and ast.unparse(node.func).rsplit(".", 1)[-1] in ("importorskip", "skip") \
                    and ".mark." not in ast.unparse(node.func):  # pytest.mark.skip(...) makes a mark, it skips nothing
                break
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets) and re.search(r"skip|xfail", ast.unparse(node.value)):
                    break
                if any(ast.unparse(t).endswith("__test__") for t in targets) and isinstance(node.value, ast.Constant) \
                        and not node.value.value:  # `__test__ = False` on the module or on a case: nothing is collected
                    break
        else:
            continue
        text = " ".join(ast.unparse(stmt).split())
        found[text[:60] + "…" * (len(text) > 60)] += 1
    return found


def _deny(text: str) -> set[str]:
    try:
        return set(json.loads(text)["permissions"]["deny"])
    except (ValueError, KeyError, TypeError):
        return set()


def _classes_in(text: str) -> dict[str, tuple[str, ...]]:
    """The CLASSES table a copy of this script holds, and its PROSE as "how we work prose"; empty if unreadable."""
    found: dict[str, tuple[str, ...]] = {}
    try:
        for node in ast.parse(text).body:
            name = node.targets[0].id if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) else ""
            if name in ("CLASSES", "PROSE"):
                value = ast.literal_eval(node.value)
                found.update({k: tuple(v) for k, v in value.items()} if name == "CLASSES" else {"how we work prose": tuple(value)})
    except (SyntaxError, ValueError):
        return {}
    return found


def _moved(words: str, was: float, now: float | None, verb: str) -> str:
    """One gate number's change as a plain clause: 'raises the tooling budget from 170 s to 200 s'."""
    what, _, unit = words.partition("|")
    return f"removes {what} (it was {was:g}{unit})" if now is None else f"{verb} {what} from {was:g}{unit} to {now:g}{unit}"


def _gone(old: str, new: str, pool: Counter | None = None) -> list[str]:
    """The names of the test cases the old text has and the new one lacks, unless the change adds the same body back (a
    rename, a move): `pool` is its credits, each spent on one case (default: the new text's own). An unparsable file loses all."""
    try:
        was, now = _cases(old), _cases(new)
    except (SyntaxError, ValueError):
        return ["a test file that does not parse"]
    pool = Counter(credit for _, credit in (now - was).elements()) if pool is None else pool
    names = set()
    for name, credit in sorted((was - now).elements()):
        if pool[credit] > 0:
            pool[credit] -= 1
        else:
            names.add(name)
    return sorted(names)


def caps(repo: Path, base: str, head: str, by: dict[str, str]) -> list[str]:
    """Hold b's sentences for a gate loosened by a number: a cap raised or removed, a minimum lowered."""
    found = []
    for table, verb, sign in ((CAPS, "raises", 1), (MINS, "lowers", -1)):
        for path, words in table.items():
            if path in by:
                old, new = (_numbers(path, t, words) for t in _sides(repo, base, head, by[path], path))
                found += [_moved(words.get(label, label), was, new.get(label), verb) for label, was in old.items()
                          if label not in new or (new[label] - was) * sign > 0]
    return found


def loosened(repo: Path, base: str, head: str, by: dict[str, str]) -> list[str]:
    """Flag sentences naming a gate taken out: a path out of a class or of the prose, a deny rule removed."""
    found = []
    if "scripts/danger.py" in by:
        old, new = (_classes_in(t) for t in _sides(repo, base, head, by["scripts/danger.py"], "scripts/danger.py"))
        found += [f"takes {pattern} out of the {name} class in scripts/danger.py"
                  for name, patterns in old.items() for pattern in patterns if pattern not in new.get(name, ())]
    if ".claude/settings.json" in by:
        old, new = (_deny(t) for t in _sides(repo, base, head, by[".claude/settings.json"], ".claude/settings.json"))
        found += [f"removes the deny rule {rule} from .claude/settings.json" for rule in sorted(old - new)]
    return found


def _specs(doc: dict) -> set[str]:
    """A manifest's dependency specs, and the lockfile's [manifest] table (the workspace's requirements)."""
    project = doc.get("project", {})
    groups = [project.get("dependencies", []), doc.get("build-system", {}).get("requires", []),
              *project.get("optional-dependencies", {}).values(), *doc.get("dependency-groups", {}).values()]
    found = {spec for specs in groups for spec in specs if isinstance(spec, str)}
    if "manifest" in doc:
        found.add(f"manifest {json.dumps(doc['manifest'], sort_keys=True, default=str)}")
    return found


def _beyond(doc: dict) -> dict:
    """A manifest or lockfile without its dependency entries: what is left is not one."""
    rest = json.loads(json.dumps(doc, default=str))
    rest.get("project", {}).pop("dependencies", None)
    rest.get("project", {}).pop("optional-dependencies", None)
    rest.pop("dependency-groups", None)
    rest.get("build-system", {}).pop("requires", None)
    rest.pop("manifest", None)
    rest.pop("package", None)
    return rest


def _outside(old: str, new: str) -> bool:
    """Does a manifest change beyond its dependency entries? One that does not parse cannot be shown not to."""
    try:
        return _beyond(tomllib.loads(old)) != _beyond(tomllib.loads(new))
    except tomllib.TOMLDecodeError:
        return True


def manifests_beyond(repo: Path, base: str, head: str) -> list[str]:
    """The pyproject.toml files the change moves beyond their dependency entries: pytest's own config sits there, so they are
    how we work (referee code), though `touches` spells them dependencies. The doors pass them to `work_paths` as `beyond`."""
    return [p for s, p in changes(repo, base, head) if _fold(p).rpartition("/")[2] == "pyproject.toml" and _outside(*_sides(repo, base, head, s, p))]


def _packages(doc: dict) -> dict[tuple[str, str], dict]:
    """A lockfile's packages as {(name, version): the package}."""
    return {(p.get("name", ""), p.get("version", "")): p for p in doc.get("package", [])}


def _where(package: dict) -> str:
    """Where a package comes from and the hashes of what is installed."""
    return json.dumps({k: package.get(k) for k in ("source", "sdist", "wheels")}, sort_keys=True, default=str)


def _off_registry(package: dict) -> bool:
    """Is the package locked from anywhere but the default registry: a git or url source, a path, another index?"""
    return package.get("source") != {"registry": DEFAULT_REGISTRY}


def dependencies(repo: Path, base: str, head: str, by: dict[str, str]) -> list[str]:
    """Flag sentences: any change to a manifest or a lockfile, naming what it adds, removes or re-sources (a package locked
    from a git, url, path or other-index source included), and the entries that are no dependency."""
    found = []
    for path, status in by.items():
        if "dependencies" not in touches(path):
            continue
        old, new = _sides(repo, base, head, status, path)
        try:
            before, after = (tomllib.loads(t) if t else {} for t in (old, new))
        except tomllib.TOMLDecodeError:
            found.append(f"changes dependencies in {_label(path)} (it does not parse)")
            continue
        pkg_was, pkg_now = _packages(before), _packages(after)
        was = _specs(before) | {f"{n} {v}".strip() for n, v in pkg_was}
        now = _specs(after) | {f"{n} {v}".strip() for n, v in pkg_now}
        moved = sorted(f"{n} {v}".strip() for (n, v), pkg in pkg_was.items() if (n, v) in pkg_now and _where(pkg_now[n, v]) != _where(pkg))
        off = sorted(f"{n} {v}".strip() for (n, v), pkg in pkg_now.items() if (n, v) not in pkg_was and _off_registry(pkg))
        delta = "; ".join(part for part in (f"adds {_list(sorted(now - was))}" if now - was else "",
                                            f"removes {_list(sorted(was - now))}" if was - now else "",
                                            f"changes the source or hashes of {_list(moved)}" if moved else "",
                                            f"takes {_list(off)} from a source other than the default registry" if off else "")
                          if part)
        beyond = _outside(old, new)
        name = _label(path)
        found.append(f"changes dependencies in {name}: {delta}" + ("; and other entries of the file" if beyond else "") if delta
                     else f"changes {name} beyond its dependency entries" if beyond else f"changes {name}, with no dependency entry moved")
    return found


def _reach(lines: Sequence[str]) -> list[str]:
    """What the added lines let Loom reach, each scope or signing setting they name whole, once."""
    return list(dict.fromkeys(
        f"the {'Apple signing setting' if m[0].startswith(('CODE_SIGN_', 'DEVELOPMENT_TEAM', 'PROVISIONING_PROFILE')) else 'scope'} "
        f"{w[0][:80]}" for line in lines for w in re.finditer(r"[\w./:@%+~-]+", line) for m in _CREDENTIAL.finditer(w[0])))


def credentials(manifest: kinds.Manifest, by: dict[str, str], added: Callable[[str], list[str]]) -> list[str]:
    """Hold e, as what Loom can now reach: the credentials class by path, and an added OAuth scope or signing setting
    anywhere else that is no test and no part of how we work (there, the lines that name them are the check itself)."""
    return _in("gives Loom new access: credential handling in", [p for p in by if "credentials" in touches(p)]) + [
        f"gives Loom new access: {_list(reach)} in {_label(path)}" for path in by
        if "how we work" not in touches(path) and not is_test(manifest, path) and not _fold(path).startswith("tests/")
        and (reach := _reach(added(path)))]


def outside(repo: Path, base: str, manifest: kinds.Manifest, by: dict[str, str], added: Callable[[str], list[str]]) -> list[str]:
    """Flag sentences, for code that is no test: an outside host a line added names (the base tree not mentioning it), and
    a destructive store change added under the store or in a migration."""
    found, seen = [], set()
    for path in by:
        if is_test(manifest, path) or _fold(path).startswith("tests/"):
            continue
        if role(manifest, path) == "code":
            for host in dict.fromkeys(m[1] for line in added(path) for m in _HOST.finditer(line)):
                if host.lower() not in seen and not _LOCAL.match(host) and not _known(repo, base, host):
                    seen.add(host.lower())
                    found.append(f"adds the outside host {host} in {_label(path)}")
        if _fold(path).startswith("src/loom/storage/") or "migrat" in path.lower():
            if hit := _destructive(added(path)):
                found.append(f"adds a destructive store change ({hit}) in {_label(path)}")
    return found


def collected(repo: Path, base: str) -> list[str]:
    """The file name patterns pytest collects as `base` (main) configures it: `python_files` of its pyproject.toml, else `test_*.py`. Main's,
    never the head's: a change cannot widen what it is judged by. A pytest.ini, tox.ini or setup.cfg in main is not read, so none is collected."""
    held = git(repo, "ls-tree", "--name-only", base, "pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg").split()
    if set(held) - {"pyproject.toml"}:
        return []
    try:
        conf = tomllib.loads(blob(repo, base, "pyproject.toml")).get("tool", {}).get("pytest", {}).get("ini_options", {}) if held else {}
    except tomllib.TOMLDecodeError:
        return []
    files = conf.get("python_files", "test_*.py")
    return files.split() if isinstance(files, str) else list(files)


def removed_tests(repo: Path, base: str, head: str, manifest: kinds.Manifest, by: dict[str, str]) -> list[str]:
    """Flag sentences: test cases (tests, helpers, fixtures, classes) gone or altered at the head, in any test file, and a module-level skip added,
    in a new file too; not a case moved (to a file pytest collects) or renamed with its body kept, nor a new one. Limits, not read: the same body
    already in a file the change leaves alone (a loss, a review too many) and the rows of a renamed parametrized test."""
    files = {path: _sides(repo, base, head, status, path) for path, status in by.items() if path.endswith(".py") and is_test(manifest, path)}
    pool: Counter = Counter()
    names = collected(repo, base)  # only a file pytest collects can take a case in: a case moved elsewhere is a case lost
    for old, new in (v for p, v in files.items() if any(fnmatch.fnmatchcase(p.rsplit("/", 1)[-1], g) for g in names)):
        try:
            pool.update(credit for _, credit in (_cases(new) - _cases(old)).elements())
        except (SyntaxError, ValueError):
            pass  # a file that was there and does not parse is said below
    found = []
    for path, (old, new) in files.items():
        if gone := _gone(old, new, pool):
            found.append(f"removes or changes the test cases {', '.join(gone)} in {_label(path)}")
        try:
            added = sorted((_skips(new) - _skips(old)).elements())
        except (SyntaxError, ValueError):
            added = []  # `_gone` has already said the file does not parse
        if added:
            found.append(f"adds a module-level skip to {_label(path)}: {'; '.join(added)}")
    return found


def removed_citations(repo: Path, base: str, head: str, manifest: kinds.Manifest, by: dict[str, str]) -> list[str]:
    """Flag sentences: an ADR citation (the comment that names the rule a constraint comes from) the change takes out
    of executable code. A citation that moves between files of the change is not taken out."""
    net: Counter = Counter()
    where: dict[str, str] = {}
    for path, status in by.items():
        if role(manifest, path) != "code":
            continue
        old, new = (Counter(" ".join(m.split()) for m in _CITATION.findall(t)) for t in _sides(repo, base, head, status, path))
        net.update(old)
        net.subtract(new)
        for cite in old - new:
            where.setdefault(cite, _label(path))
    return [f"removes the ADR citation {cite} from {where[cite]}" for cite, n in sorted(net.items()) if n > 0]


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def _in(what: str, paths: Sequence[str]) -> list[str]:
    return [f"{what} {_list([_label(p) for p in paths])}"] if paths else []


def landing(repo: Path, base: str, head: str, history: str, fit: dict, mutation: str | None = None,
            manifest: kinds.Manifest | None = None, subject: str | None = None) -> dict:
    """`assess`, plus its holds (letter, sentence) in letter order, its flags, and the sentence that refuses its header."""
    manifest = manifest or kinds.load_manifest(kinds.default_manifest_path())
    subject = subject if subject is not None else git(repo, "log", "-1", "--format=%s", head).strip()
    result = assess(repo, base, head, history, fit, mutation, manifest)
    by = {path: status for status, path in changes(repo, base, head)}

    @cache
    def added(path: str) -> list[str]:
        return added_lines(repo, base, head, path) if by[path] != "D" else []
    prose, referee = work_paths(by, manifests_beyond(repo, base, head))
    work, access = LETTERS["how we work"], LETTERS["credentials"]
    asked = [(LETTERS["decision text"], s) for s in result["authority"]] + [(work, s) for s in _in("changes how we work in", prose)]
    asked += [(work, s) for s in caps(repo, base, head, by)] + [(access, s) for s in credentials(manifest, by, added)]
    flags = [f"its estimated harm is {result['harm']:.1%}, over the line of {result['line']:.1%}"] if result["over"] else []
    flags += _in("changes the schema in", [p for p in by if "schema" in touches(p)]) + _in("changes referee code in", referee)
    flags += loosened(repo, base, head, by) + dependencies(repo, base, head, by) + outside(repo, base, manifest, by, added)
    flags += removed_tests(repo, base, head, manifest, by) + removed_citations(repo, base, head, manifest, by)
    flags += _in("touches the sensitive paths", [p for p in by if "sensitive" in touches(p)])
    return {**result, "holds": sorted(((k, _one_line(s)) for k, s in asked), key=lambda h: h[0]),
            "flags": [_one_line(f) for f in flags], "refused": contradiction(subject, touched(repo, base, head, manifest))}


def render_outcome(result: dict) -> str:
    """The `outcome` output, one fact per line, tab-separated: harm, authority, each hold (letter, sentence), each flag,
    and `refuse` when the header contradicts the diff."""
    return "\n".join([f"harm\t{_one_line(result['harm_line'])}", f"authority\t{_one_line(result['authority_line'])}",
                      *(f"hold\t{letter}\t{text}" for letter, text in result["holds"]),
                      *(f"flag\t{text}" for text in result["flags"]),
                      *([f"refuse\t{_one_line(result['refused'])}"] if result["refused"] else [])])


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="danger.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    out = sub.add_parser("outcome", help="print harm, authority, each hold (a decision) and each flag (a review) of base..head (the PR doors)")
    out.add_argument("--repo", type=Path, default=Path.cwd())
    out.add_argument("--base", required=True, help="the commit the change is measured against")
    out.add_argument("--head", default="HEAD", help="a commit, or a tree when --subject names the commit's header")
    out.add_argument("--subject", default=None, help="the commit header (default: --head's own)")
    out.add_argument("--history", default=None, help="where recent churn is read from (default: --base)")
    out.add_argument("--mutation", choices=MUTATIONS, default=None, help="the Outcome line's mutation result")
    out.add_argument("--fit", type=Path, default=None, help=f"default: ${FIT_ENV}, else scripts/danger-fit.json")
    args = parser.parse_args(argv)
    try:
        fit = load_fit(args.fit or default_fit_path())
        text = render_outcome(landing(args.repo, args.base, args.head, args.history or args.base, fit, args.mutation, subject=args.subject))
        print(text.encode("utf-8", "backslashreplace").decode("utf-8"))  # a path byte git gave us stays printable
    except (FitError, RuntimeError, kinds.ManifestError) as exc:
        print(f"danger: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
