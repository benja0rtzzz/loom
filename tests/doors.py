"""Test support for the PR doors (scripts/pr_open.py, scripts/pr_land.py and their wrappers): one world, two ways to run it.

`Stub` is the world: the files a canned `gh` serves and logs (the goal issue, PR view, list and diff, body edits), the
answer of a stubbed `danger.py`, the fit and code index a real one reads. `Lane` (a worker's clone) and `Land` (the
governor's) run a door either as a process (`bash scripts/pr-open.sh`, the stubs as shell scripts: tests/test_pr_doors.py)
or in-process (`pr_open.main(argv, Memory(...))`: tests/test_pr_open.py and tests/test_pr_land.py), where `Memory` is a
`Shell` that answers gh, the suite's uv and the scripts from Python (the tracker door runs for real, over the gh stub) and
runs git for real. `Scripted` is the landing without a repository at all: the git answers are state in memory. Not a test module.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest import mock

from .support import copy_tree

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import danger  # noqa: E402
import kinds  # noqa: E402
import pr_door  # noqa: E402
import pr_land  # noqa: E402
import pr_open  # noqa: E402
import tooling_map  # noqa: E402
import tracker  # noqa: E402

PR_URL = "https://github.com/o/r/pull/1"
# The goal issue the doors read: its title makes the goal's branch (`goal/38-doors-one-pr-per-goal`), its checklist is
# what a unit covers and ticks.
ISSUE = "38"
ISSUE_TITLE = "Doors: one PR per goal"
GOAL = "goal/38-doors-one-pr-per-goal"
CHECKLIST = ["the first checklist line", "the second checklist line", "the third checklist line"]
BUDGET_FILE = _REPO_ROOT / "tests" / "budget.py"  # the budgets a landing's main holds in these worlds (scripts/pr_land.py reads them from main)
# The pytest settings a landing's main holds: the landing runs the suite by these, never by the PR's own (scripts/pr_land.py).
MAIN_PYPROJECT = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\naddopts = "-m \'not real_inference\'"\nmarkers = ["tooling: t", "real_inference: r"]\n'
# A well-formed landing record (module-routine.md, Reports and the outcome line); pr-land.sh requires one.
OUTCOME = "Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95"
# The suite's two groups, as pr-land.sh passes them to pytest.
PRODUCT_MARK = "not tooling and not real_inference"
TOOLING_MARK = "tooling and not real_inference"
# `gh api graphql` (tracker.sh's edit-history read, run by the doors) serves $STUB_THREAD, else an unedited PR.
UNEDITED = {"data": {"repository": {"issueOrPullRequest": {
    "__typename": "PullRequest", "body": "", "userContentEdits": {"totalCount": 0, "nodes": []}}}}}
# The fit the doors read (scripts/danger.py, via DANGER_FIT): a lone feature signal is 26.9%, two cross a line of 40%; the
# stub's own line is 99%, so no door test flags on harm unless it moves it. Most door tests do not run danger.py: DANGER_BIN
# is a stub that prints a clean `outcome` answer. REAL runs the script itself, for the tests of what the doors do with its
# answer. tests/test_danger.py holds the detection.
REAL = {"DANGER_BIN": ""}
AUTHORITY_NONE = "Authority: none (no decision text changed)"
AUTHORITY_DESIGN = "Authority: present, the diff changes a decision: changes the decision text of DESIGN.md"
CLEAN = {"authority_line": "Authority: none (a stub)", "harm_line": "Harm estimate: 0.0% against a line of 99.0% (a stub)"}
FIT = {
    "features": ["contracts_or_config", "churn", "feature", "mutation_unproven"], "intercept": -2.0,
    "weights": {"contracts_or_config": 1.5, "churn": 1.0, "feature": 1.0, "mutation_unproven": 0.0},
    "line": 0.99, "churn": {"window": 10, "min": 3}, "noncode": [20, 0], "history": True,
}
# The tables scripts/danger.py reads from the code index (its `recent_sets`), empty: the sandbox repos hold all the history
# a door test needs. Every Stub points LOOM_CODE_INDEX_DB at its own copy, so no door test can reach the maintainer's database.
_INDEX_SCHEMA = """
    CREATE TABLE source(id INTEGER PRIMARY KEY, role TEXT);
    CREATE TABLE git_commit(source_id INTEGER, sha TEXT, committed_at TEXT, parent_count INTEGER);
    CREATE TABLE commit_file(source_id INTEGER, sha TEXT, path TEXT);
"""
# The gh stub of a process is a shell script, so a call costs a few milliseconds, not a Python start (a door makes a
# dozen). It logs argv (each argument NUL-ended, a call ends with ^A and a newline: `Stub.calls` reads it), serves view,
# diff and graphql output from files, and `jq` writes the body of the two verbs that rewrite JSON (`pr create`, `pr edit`).
GH_STUB = """#!/bin/sh
{ for a in "$@"; do printf '%s\\0' "$a"; done; printf '\\001\\n'; } >> "$STUB_LOG"
case "$1 $2" in
"pr diff") case " $* " in *" --name-only "*) cat "$STUB_DIFF" ;; *) cat "$STUB_PATCH" ;; esac ;;
"pr view") cat "$STUB_VIEW"; echo ;;
"pr list") cat "$STUB_PRS"; echo ;;
"issue view") cat "$STUB_ISSUE" ;;
"issue edit")
    # Like GitHub: the issue keeps the body it was given, so a later `issue view` reads it.
    prev=
    for a in "$@"; do
        if [ "$prev" = "--body-file" ]; then
            issue="$(jq -c --rawfile body "$a" '.body = $body' "$STUB_ISSUE")" || exit 1
            printf '%s' "$issue" > "$STUB_ISSUE"
            break
        fi
        prev="$a"
    done ;;
"pr create"|"pr edit")
    # Like GitHub: the PR keeps the body it was given, so a later `pr view` reads it.
    prev=
    for a in "$@"; do
        if [ "$prev" = "--body" ]; then
            view="$(jq -c --arg body "$a" '.body = $body' "$STUB_VIEW")" || exit 1
            printf '%s' "$view" > "$STUB_VIEW"
            break
        fi
        prev="$a"
    done
    if [ "$2" = create ]; then echo "$STUB_URL"; printf '[{"number":1,"state":"OPEN","url":"%s"}]' "$STUB_URL" > "$STUB_PRS"; fi ;;
"repo view") echo "o/r" ;;
"api graphql")
    if [ -n "${STUB_THREAD:-}" ]; then cat "$STUB_THREAD"; echo
    elif [ -s "$STUB_ISSUE" ]; then jq -c '{data: {repository: {issueOrPullRequest: {__typename: "Issue", body: .body, userContentEdits: {totalCount: 0, nodes: []}}}}}' "$STUB_ISSUE"
    else printf '%s\\n' "$STUB_UNEDITED"; fi ;;
esac
"""
# The stub of `uv` for the suite: it logs argv, cwd, the checked-out commit, its parent, its files and whether a caller's
# venv leaked in; it fails when the tree carries a FAIL file, and with MOVE_MAIN set it pushes to origin's main mid-run, as
# a concurrent landing would. It prints the line tests/budget.py prints (`suite: <group> <s>s CPU ...`), STUB_CPU seconds.
UV_STUB = """#!/bin/sh
head="$(git rev-parse HEAD 2>/dev/null)"
parent="$(git rev-parse HEAD^ 2>/dev/null)"
ls -A | jq -nRac --arg cwd "$(pwd -P)" --arg head "$head" --arg parent "$parent" '[inputs] | sort as $files
    | {argv: $ARGS.positional, cwd: $cwd, head: $head, parent: $parent, files: $files, venv: env.VIRTUAL_ENV,
       report: env.LOOM_SUITE_REPORT, lock: env.LOOM_SUITE_LOCK, door_uv: env.DOOR_UV}' \\
    --args -- "$@" >> "$UV_LOG"
if [ -n "${MOVE_MAIN:-}" ]; then git push -q "$MOVE_MAIN" HEAD:main >/dev/null 2>&1; fi
fail() { echo "$1"; echo "1 failed in 0.01s" >&2; exit 1; }
prev=
for a in "$@"; do
    if [ "$prev" = --package ] && [ "${FAIL_PACKAGE:-}" = "$a" ]; then
        fail "FAILED connectors/x/tests/test_member.py::test_member_boom"
    fi
    prev="$a"
done
if [ -e FAIL ]; then fail "FAILED tests/test_x.py::test_boom"; fi
if [ -e FAIL_TOOLING ]; then
    for a in "$@"; do
        if [ "$a" = "tooling and not real_inference" ]; then fail "FAILED tests/test_t.py::test_tool_boom"; fi
    done
fi
group=product
for a in "$@"; do if [ "$a" = "tooling and not real_inference" ]; then group=tooling; fi; done
cpu="${STUB_CPU:-1.5}"
if [ "$group" = tooling ] && [ -n "${STUB_CPU_TOOLING:-}" ]; then cpu="$STUB_CPU_TOOLING"; fi
if [ "${NO_CPU_LINE:-}" != 1 ] && [ "${NO_CPU_LINE:-}" != "$group" ]; then echo "suite: $group ${cpu}s CPU of a 80s budget, 2.0s wall" >&2; fi
echo "3 passed in 0.01s"
"""


def issue_body(boxes=(False, False, False), lines=CHECKLIST, decided=()) -> str:
    """A goal issue's body: a checklist whose boxes are ticked as `boxes` says (the tracker door reads the same lines), and the
    `## Decided` lines given, as they are typed."""
    tasks = "\n".join(f"- [{'x' if ticked else ' '}] {line}" for ticked, line in zip(boxes, lines))
    ruled = "\n## Decided\n" + "\n".join(decided) + "\n" if decided else ""
    return f"## Why\nA goal.\n\n## Checklist (each line's proof: a test that fails without it)\n{tasks}\n\n## Done\nWhen the demo is accepted.\n{ruled}"


def outcome_text(harm=CLEAN["harm_line"], authority=CLEAN["authority_line"], holds=(), flags=(), refuse=None) -> str:
    """The `outcome` lines of a stubbed danger.py: harm, authority, then each hold (letter, sentence[, never]), flag, and
    the sentence that refuses a header."""
    lines = [f"harm\t{harm}", f"authority\t{authority}", *("hold\t" + "\t".join(h) for h in holds),
             *(f"flag\t{f}" for f in flags), *([f"refuse\t{refuse}"] if refuse else [])]
    return "\n".join(lines) + "\n"


DOOR_EXPORTS = ("DOOR_UV", "LOOM_SUITE_REPORT")  # what the doors set for the processes they start: a landing runs these tests with both in their environment


def clean_env(extra: dict) -> dict:
    # A suite run from inside a git hook inherits GIT_DIR/GIT_INDEX_FILE, which would point the doors' git calls at the real
    # repo instead of the sandbox; the suite's own GIT_CONFIG_* isolation (conftest) stays. A door's own exports go too: the
    # stub `UV` a fixture sets must be the binary used, whatever runs the tests.
    env = {k: v for k, v in os.environ.items() if (not k.startswith("GIT_") or k.startswith("GIT_CONFIG")) and k not in DOOR_EXPORTS}
    env.update(extra)
    return env


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True, env=clean_env({})).stdout.strip()


class Stub:
    """The world a door sees: what the canned gh serves, what the stubbed danger.py answers, the fit and the code index."""

    def __init__(self, tmp_path: Path):
        self.gh = tmp_path / "gh-stub"
        self.gh.write_text(GH_STUB)
        self.gh.chmod(0o755)
        self.log = tmp_path / "gh.log"
        self.log.write_text("")
        self.view = tmp_path / "view.json"
        self.diff = tmp_path / "diff.txt"
        self.patch = tmp_path / "patch.txt"
        self.patch.write_text("")
        self.thread = tmp_path / "thread.json"
        self.fit = tmp_path / "fit.json"
        self.set_fit()
        self.index = tmp_path / "code-index.db"
        index = sqlite3.connect(self.index)
        index.executescript(_INDEX_SCHEMA)
        index.close()
        self.outcome = tmp_path / "outcome.txt"
        self.outcome.write_text(outcome_text())
        self.danger = tmp_path / "danger-stub"
        self.danger.write_text('#!/bin/sh\ncat "$STUB_OUTCOME"\n')
        self.danger.chmod(0o755)
        self.issue = tmp_path / "issue.json"  # the goal issue `gh issue view` serves and `gh issue edit` rewrites
        self.prs = tmp_path / "prs.json"  # the PRs `gh pr list` serves: `gh pr create` adds the one it opens
        self.prs.write_text("[]")
        self.set_issue()
        self.govlog = tmp_path / "state" / "log.sqlite"  # the governor log: the CPU figures of a landing are kept beside it

    def set_fit(self, **overrides) -> None:
        self.fit.write_text(json.dumps({**FIT, **overrides}))

    def set_issue(self, title: str = ISSUE_TITLE, body: str | None = None, labels: tuple = ()) -> None:
        self.issue.write_text(json.dumps({"title": title, "body": issue_body() if body is None else body,
                                          "labels": [{"name": name} for name in labels]}))

    def issue_body(self) -> str:
        return json.loads(self.issue.read_text())["body"]

    def boxes(self) -> list[bool]:
        """Which checklist boxes of the goal issue are ticked now (none, once the issue is gone)."""
        return [task.ticked for task in pr_open.checklist(self.issue_body())] if self.issue.exists() else []

    def set_body_edits(self, n: int) -> None:
        """The PR's body has taken n edits, each a rewrite of the text (so each counts).
        Like GitHub, a body edited at all also lists its original: n edits read n + 1."""
        thread = json.loads(json.dumps(UNEDITED))
        edits = thread["data"]["repository"]["issueOrPullRequest"]["userContentEdits"]
        edits["nodes"] = [{"diff": f"revision {i}"} for i in range(n, -1, -1)] if n else []
        edits["totalCount"] = len(edits["nodes"])
        self.thread.write_text(json.dumps(thread))

    def edits(self) -> int:
        """What `tracker.sh edits --count` reads from the thread above."""
        if not self.thread.exists():
            return 0
        nodes = json.loads(self.thread.read_text())["data"]["repository"]["issueOrPullRequest"]["userContentEdits"]["nodes"]
        return max(len(nodes) - 1, 0)

    def env(self) -> dict:
        env = {
            "GH": str(self.gh),
            "STUB_LOG": str(self.log),
            "STUB_VIEW": str(self.view),
            "STUB_DIFF": str(self.diff),
            "STUB_PATCH": str(self.patch),
            "STUB_UNEDITED": json.dumps(UNEDITED),
            "STUB_URL": PR_URL,
            "DANGER_FIT": str(self.fit),
            "LOOM_CODE_INDEX_DB": str(self.index),
            "DANGER_BIN": str(self.danger),
            "STUB_OUTCOME": str(self.outcome),
            "STUB_ISSUE": str(self.issue),
            "STUB_PRS": str(self.prs),
            "GOVLOG_DB": str(self.govlog),
        }
        if self.thread.exists():
            env["STUB_THREAD"] = str(self.thread)
        return env

    def calls(self) -> list[list[str]]:
        records = self.log.read_text(encoding="utf-8").split("\x01\n")
        return [record.split("\0")[:-1] for record in records if record]

    def verbs(self) -> list[tuple[str, str]]:
        return [tuple(c[:2]) for c in self.calls()]


# --- the in-process world -------------------------------------------------------------------------------


def _captured(call, *args) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = call(*args)
    return code, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def _environ(env: dict):
    """os.environ as the door's env says, for what runs in this process (danger.py reads its fit and index there)."""
    saved = dict(os.environ)
    os.environ.update({k: v for k, v in env.items() if k in ("DANGER_FIT", "LOOM_CODE_INDEX_DB")})
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


class Memory(pr_door.Shell):
    """A Shell that answers the way the stubs of a process do, without starting one: gh from the Stub's files (logging
    its calls to the same log), the stubbed or the real danger.py, kinds.py and tracker.sh's count, the suite's uv.
    git runs for real unless a `world` (Scripted) answers it."""

    def __init__(self, stub: Stub, env: dict, cwd=None, world=None):
        super().__init__(env=env, cwd=cwd)
        self.stub, self.world = stub, world
        self.ran: list[list[str]] = []
        self.suites: list[dict] = []
        self.cites: list[list[str]] = []

    def run(self, argv, *, cwd=None, env=None, merge=False):
        argv = [str(a) for a in argv]
        self.ran.append(argv)
        program, name = argv[0], Path(argv[0]).name
        if program == self.gh_bin:
            return self._gh(argv[1:])
        if name == "tracker.sh":
            if argv[1:2] == ["edit"]:  # the real tracker door, whose gh answers from the stub's files: it refuses what is more than a box
                out, err = io.StringIO(), io.StringIO()
                gh = lambda _door, *args: tracker.Result(*(lambda done: (done.returncode, done.stdout, done.stderr))(self._gh(list(args))))  # noqa: E731
                with mock.patch.object(tracker.Door, "gh", gh):
                    code = tracker.main(argv[1:], self.env, out, err)
                return pr_door.Proc(code, out.getvalue(), err.getvalue())
            return pr_door.Proc(0, f"{self.stub.edits()}\n")
        if name == "govlog.py":
            self.cites.append(argv)
            return pr_door.Proc(0, "")
        if program == self.env.get("DANGER_BIN"):
            return pr_door.Proc(0, Path(self.env["STUB_OUTCOME"]).read_text())
        if any(Path(a).name == "danger.py" for a in argv[1:]):
            return self._danger(argv, cwd)
        if any(Path(a).name == "kinds.py" for a in argv[1:]):
            if self.world is not None:  # no repository to look at: the world says what the main checkout holds
                return pr_door.Proc(*self.world.stray)
            code, out, err = _captured(kinds.main, ["untracked", argv[-1]])
            return pr_door.Proc(code, out, err)
        if program == self.uv_bin and program != "uv":
            return self._suite(argv, cwd or self.cwd, env or self.env)
        if program == "git" and self.world is not None:
            return self.world.git(argv[1:], cwd)
        return super().run(argv, cwd=cwd, env=env, merge=merge)

    def beyond(self, repo, base, head) -> list[str]:
        """The reader of `pr_door.Shell.beyond` on a real repository; over one in memory, the paths the world says."""
        return pr_door.Shell.beyond(repo, base, head) if self.world is None else list(getattr(self.world, "beyond", []))

    def _danger(self, argv, cwd) -> pr_door.Proc:
        """The real reader, in this process. Over a repository in memory it reads one built from the same files."""
        if self.world is None:
            repo = cwd or self.cwd or "."
        else:
            assert hasattr(self.world, "danger_repo"), "the real reader needs a real repository: ask for `real_git`"
            repo = self.world.danger_repo()
        with _environ(self.env):
            code, out, err = _captured(danger.main, [*argv[argv.index("outcome"):], "--repo", str(repo)])
        return pr_door.Proc(code, out, err)

    def _gh(self, args: list[str]) -> pr_door.Proc:
        s = self.stub
        with open(s.log, "a", encoding="utf-8") as log:
            log.write("".join(f"{a}\0" for a in args) + "\x01\n")
        verb = " ".join(args[:2])
        if verb == "pr diff":
            return pr_door.Proc(0, (s.diff if "--name-only" in args else s.patch).read_text())
        if verb == "pr view":
            return pr_door.Proc(0, s.view.read_text() + "\n")
        if verb == "issue view":
            return pr_door.Proc(0, s.issue.read_text()) if s.issue.exists() else pr_door.Proc(1, "", "cat: no issue\n")
        if verb == "pr list":
            return pr_door.Proc(0, s.prs.read_text() + "\n")
        if verb == "pr create" and (fail := self.env.get("STUB_FAIL_CREATE")):  # gh refused (a revoked token) or never answered
            return pr_door.Proc(124, "", "gh: no answer in 120 s, stopped\n") if fail == "timeout" else pr_door.Proc(1, "", "HTTP 401: Bad credentials\n")
        if verb in ("pr create", "pr edit"):
            if "--body" in args:  # like GitHub: the PR keeps the body it was given, so a later `pr view` reads it
                try:
                    view = json.loads(s.view.read_text())
                    view["body"] = args[args.index("--body") + 1]
                except ValueError:
                    return pr_door.Proc(1, "", "jq: parse error\n")
                s.view.write_text(json.dumps(view, separators=(",", ":")))
            if verb == "pr create":
                s.prs.write_text(json.dumps([{"number": 1, "state": "OPEN", "url": PR_URL}]))
            return pr_door.Proc(0, PR_URL + "\n" if verb == "pr create" else "")
        if verb == "repo view":
            return pr_door.Proc(0, "o/r\n")
        if verb == "issue edit" and "--body-file" in args:  # like GitHub: the issue keeps the body it was given
            issue = json.loads(s.issue.read_text())
            issue["body"] = Path(args[args.index("--body-file") + 1]).read_text()
            s.issue.write_text(json.dumps(issue))
            return pr_door.Proc(0, "")
        if verb == "api graphql":
            if s.thread.exists():
                return pr_door.Proc(0, s.thread.read_text() + "\n")
            if s.issue.exists():  # an issue never edited, as the shell stub serves it
                return pr_door.Proc(0, json.dumps({"data": {"repository": {"issueOrPullRequest": {
                    "__typename": "Issue", "body": json.loads(s.issue.read_text())["body"], "userContentEdits": {"totalCount": 0, "nodes": []}}}}}) + "\n")
            return pr_door.Proc(0, json.dumps(UNEDITED) + "\n")
        return pr_door.Proc(0, "")

    def _suite(self, argv, cwd, env) -> pr_door.Proc:
        """The uv stub of a process, in Python: log what it saw, fail where the tree says so, print the CPU line."""
        real = lambda *a: self.world.git(list(a), cwd).stdout.strip() if self.world else pr_door.Shell.run(self, ["git", *a], cwd=cwd).stdout.strip()  # noqa: E731
        head, parent = real("rev-parse", "HEAD"), real("rev-parse", "HEAD^")
        tree, flags, argv = Path(cwd), {}, list(argv)
        flags_of_pytest = argv[argv.index("pytest") + 1:] if "pytest" in argv else []
        for flag in ("-c", "--rootdir"):  # main's pytest settings (a file outside the tree) and the root: reported apart from the argv
            if flag in argv:
                flags[flag] = argv[argv.index(flag) + 1]
                del argv[argv.index(flag):argv.index(flag) + 2]
        seen = {"argv": argv[1:], "config": Path(flags["-c"]).read_text() if "-c" in flags else None, "rootdir": flags.get("--rootdir"),
                "cwd": os.path.realpath(tree), "head": head, "parent": parent,
                "files": sorted(p.name for p in tree.iterdir()), "venv": env.get("VIRTUAL_ENV"),
                "report": env.get("LOOM_SUITE_REPORT"), "lock": env.get("LOOM_SUITE_LOCK"), "door_uv": env.get("DOOR_UV")}
        self.suites.append(seen)
        if "STUB_COLLECT" in env and "--package" not in argv:  # what pytest itself would run in the tree, by the flags the door gave it
            done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-p", "no:cacheprovider", *flags_of_pytest],
                                  cwd=tree, capture_output=True, text=True, env=clean_env({"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}))
            seen["collected"] = [line for line in done.stdout.splitlines() if "::" in line]
        if env.get("MOVE_MAIN") and self.world is None:
            subprocess.run(["git", "push", "-q", env["MOVE_MAIN"], "HEAD:main"], cwd=cwd, capture_output=True, env=clean_env({}))
        if self.world is not None and env.get("MOVE_MAIN"):
            self.world.move_main()

        def fail(line: str) -> pr_door.Proc:
            return pr_door.Proc(1, f"{line}\n1 failed in 0.01s\n")

        packages = [a for prev, a in zip(argv, argv[1:]) if prev == "--package"]
        if packages and env.get("FAIL_PACKAGE") == packages[0]:
            return fail("FAILED connectors/x/tests/test_member.py::test_member_boom")
        if (tree / "FAIL").exists():
            return fail("FAILED tests/test_x.py::test_boom")
        group = "tooling" if TOOLING_MARK in argv else "product"
        if (tree / "FAIL_TOOLING").exists() and group == "tooling":
            return fail("FAILED tests/test_t.py::test_tool_boom")
        cpu = env.get("STUB_CPU_TOOLING") if group == "tooling" and env.get("STUB_CPU_TOOLING") else env.get("STUB_CPU", "1.5")
        line = "" if env.get("NO_CPU_LINE") in ("1", group) else f"suite: {group} {cpu}s CPU of a 80s budget, 2.0s wall\n"
        return pr_door.Proc(0, line + "3 passed in 0.01s\n")


def run_door(door, args, shell: Memory) -> subprocess.CompletedProcess:
    """A door run in-process, as a finished process would report: exit code and what it printed."""
    code, out, err = _captured(door.main, list(args), shell)
    return subprocess.CompletedProcess(args, code, out, err)


# --- a repository in memory ---------------------------------------------------------------------------


class Scripted:
    """git for a landing, answered from state: main's tip and files, the PR's commit and files, what main gained since the
    fork, what the main checkout's referee layer drifted. What needs a real repository (a conflict, a rebase, the reading
    of a quoted path) is tested on one (the sandboxes below)."""

    BASE, SHA, FORK = "b" * 40, "a" * 40, "f" * 40

    def __init__(self, tmp_path: Path):
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.tip, self.pr_sha, self.fetch_head = self.BASE, self.SHA, self.BASE
        self.main_files: dict[str, str] = {"README.md": "hello\n"}
        self.pr_files: dict[str, str] = {"change.txt": "x\n"}
        self.gained: list[str] = []  # paths main gained since the PR's merge base
        self.drift, self.subject, self.conflict = "", "feat(#7): thing", False
        self.pr_deleted: list[str] = []  # files the PR's commit deletes
        self.stray: tuple[int, str, str] = (0, "", "")  # what `kinds.py untracked` answers: exit code, stdout, stderr
        self.pr_tip = "p" * 40  # the PR's last commit as the worktree holds it
        self.pr_count = 1  # how many commits the PR puts on main's tip
        self.wt: Path | None = None
        self.log: list[list[str]] = []
        self.messages: list[str] = []  # the commit messages `git log --format=%B` gives; else the one subject

    def tree(self, ref: str) -> dict[str, str]:
        return self.pr_files | self.main_files if ref.startswith("HEAD") and not ref.startswith("HEAD~") else self.main_files

    def danger_repo(self) -> Path:
        """A real repository of the same two commits (main's files, then the PR's), for the test that asks the real
        danger.py what it reads there: the door's own git stays in memory."""
        self.built = getattr(self, "built", 0) + 1
        repo = self.work.parent / f"danger-repo-{self.built}"
        repo.mkdir()

        def run(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.x", "-c", "commit.gpgsign=false", *args],
                           check=True, capture_output=True, env=clean_env({}))

        run("init", "-q", "-b", "main")
        for files, message in ((self.main_files, "base"), (self.pr_files, self.subject)):
            for name, text in files.items():
                if text or files is self.pr_files:  # the empty files that stand for the tests of the map are not the subject
                    (repo / name).parent.mkdir(parents=True, exist_ok=True)
                    (repo / name).write_text(text)
            for name in self.pr_deleted if message != "base" else []:
                (repo / name).unlink()
            run("add", "-A")
            run("commit", "-q", "--allow-empty", "-m", message)
        return repo

    def move_main(self) -> None:
        self.tip = "m" * 40

    def git(self, args: list[str], cwd=None) -> pr_door.Proc:
        self.log.append(list(args))
        args = list(args)
        while args[:1] in (["-C"], ["-c"]):  # the worktree to act in, and the settings a door gives (its hooks path, a committer)
            cwd, args = (args[1] if args[0] == "-C" else cwd), args[2:]
        ok = lambda out="": pr_door.Proc(0, out)  # noqa: E731
        miss = pr_door.Proc(128, "", "fatal: path does not exist\n")
        head = args[0] if args else ""
        if args[:2] == ["rev-parse", "--git-common-dir"]:
            return ok(".git\n")
        if head == "fetch":
            self.fetch_head = self.pr_sha if args[-1].startswith("refs/pull/") else self.tip
            return ok()
        if args[:2] == ["rev-parse", "FETCH_HEAD"]:
            return ok(self.fetch_head + "\n")
        if args[:2] == ["rev-parse", "HEAD"]:
            return ok(self.pr_tip + "\n")
        if args[:2] == ["rev-parse", "HEAD^"]:
            return ok(self.tip + "\n")
        if args[:2] == ["rev-list", "--count"]:
            return ok(f"{self.pr_count}\n")
        if head == "diff" and "--" in args:  # the main checkout's referee layer against main
            return ok(self.drift)
        if args[:3] == ["worktree", "add", "-q"]:
            self.wt = Path(args[4])
            self.wt.mkdir(parents=True)
            for name, text in (self.main_files | {}).items():
                (self.wt / name).parent.mkdir(parents=True, exist_ok=True)
                (self.wt / name).write_text(text)
            return ok()
        if head == "cherry-pick":
            if self.conflict:
                return pr_door.Proc(1, "CONFLICT (content): Merge conflict in README.md\n", "error: could not apply\n")
            for name, text in self.pr_files.items():
                (self.wt / name).parent.mkdir(parents=True, exist_ok=True)
                (self.wt / name).write_text(text)
            for name in self.pr_deleted:
                (self.wt / name).unlink()
            return ok()
        if head == "merge-base":
            return ok(self.FORK + "\n")
        if head == "diff" and "--no-renames" in args and "-z" in args:
            return ok("\0".join(self.gained) + ("\0" if self.gained else ""))
        if head == "show":
            ref, _, path = args[1].partition(":")
            files = self.tree(ref)
            return ok(files[path]) if path in files else miss
        if head == "ls-tree":
            return ok("".join(f"{n}\n" for n in sorted(self.main_files) if n.startswith("docs/decisions/")))
        if head == "diff" and "--diff-filter=d" in args:
            return ok("".join(f"{n}\0" for n in self.pr_files))
        if head == "cat-file":
            return ok() if args[-1].partition(":")[2] in self.tree("HEAD") else miss
        if head == "log":
            return ok(("\0".join(self.messages) if self.messages and "--format=%B%x00" in args else self.subject) + "\n")
        if args[:2] == ["worktree", "remove"]:
            if self.wt is not None and self.wt.exists():
                shutil.rmtree(self.wt, ignore_errors=True)
            return ok()
        return ok()


# --- sandboxes: a worker's clone, the governor's --------------------------------------------------------


def origin_and_clone(root: Path, email: str) -> tuple[Path, Path]:
    """A bare `origin` and a clone of it with one commit on main, pushed."""
    origin, work = root / "origin.git", root / "work"
    git(["init", "-q", "--bare", "-b", "main", str(origin)], root)
    git(["clone", "-q", str(origin), str(work)], root)
    git(["config", "user.email", email], work)
    git(["config", "user.name", email[0].upper()], work)
    git(["checkout", "-q", "-B", "main"], work)
    (work / "README.md").write_text("hello\n")
    git(["add", "README.md"], work)
    git(["commit", "-q", "-m", "init"], work)
    git(["push", "-q", "-u", "origin", "main"], work)
    return origin, work


def copy_sandbox(template: Path, dest: Path) -> tuple[Path, Path]:
    """Each test gets its own copy of a module's template repos (built once: the git setup, not the doors, was most of
    this file's time); the clone's remote is re-pointed at the copy, so no test ever writes to the template."""
    origin, work = dest / "origin.git", dest / "work"
    copy_tree(template / "origin.git", origin)
    copy_tree(template / "work", work)
    config = work / ".git" / "config"
    text = config.read_text()
    assert str(template / "origin.git") in text, "the clone's remote is not the template's origin"
    config.write_text(text.replace(str(template / "origin.git"), str(origin)))
    return origin, work


class Lane:
    """A clone of a bare `origin` with main pushed, checked out on `lane`; pr-open run as a process or in-process. The goal
    issue is number 38 (`Stub.set_issue`), its branch on origin `GOAL`; `start` makes the branch of another unit."""

    @staticmethod
    def build(root: Path) -> None:
        _, work = origin_and_clone(root, "w@example.com")
        git(["checkout", "-q", "-b", "lane"], work)

    def __init__(self, tmp_path: Path, template: Path, inproc: bool = False):
        self.origin, self.work = copy_sandbox(template, tmp_path)
        self.root, self.stub, self.inproc = tmp_path, Stub(tmp_path), inproc
        self.stub.view.write_text(json.dumps({"state": "OPEN", "url": PR_URL, "number": 1}))
        self.tmpdir = tmp_path / "tmp"  # the door's temp files and its throwaway worktree go here, and must be gone
        self.tmpdir.mkdir()
        self.memory: Memory | None = None
        self.on_push = None  # a function to run just before the door's next push: another pusher getting there first
        self.msg = tmp_path / "msg.txt"
        self.write_msg("feat(#38): add a thing\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")

    def write_msg(self, text):
        self.msg.write_text(text, encoding="utf-8")

    def stage(self, name="change.txt", content="x\n"):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        git(["add", name], self.work)

    def commit(self, name):
        self.stage(name)
        git(["commit", "-q", "-m", f"feat(#38): {name}"], self.work)

    def head(self):
        return git(["rev-parse", "HEAD"], self.work)

    def ahead(self) -> int:
        """Commits the branch holds that origin/main does not."""
        return int(git(["rev-list", "--count", "origin/main..HEAD"], self.work))

    def remote(self, branch: str = GOAL) -> str | None:
        """The commit origin holds for a branch, None when it holds none."""
        done = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], capture_output=True,
                              text=True, env=clean_env({}))
        return done.stdout.strip() or None

    def goal_log(self, form: str = "%s") -> list[str]:
        """The goal branch on origin, one entry a commit in branch order (`%s` the subject, `%B` the message, `%H` the sha)."""
        out = git(["log", "--reverse", f"--format={form}%x00", f"refs/heads/main..refs/heads/{GOAL}"], self.origin)
        return [entry.strip("\n") for entry in out.split("\0") if entry.strip("\n")]

    def goal_files(self) -> list[str]:
        return git(["ls-tree", "-r", "--name-only", f"refs/heads/{GOAL}"], self.origin).splitlines()

    def body(self) -> str:
        """The body of the last commit, as git keeps it."""
        return git(["log", "-1", "--format=%b"], self.work)

    def checkout(self, branch: str) -> None:
        git(["checkout", "-q", branch], self.work)

    def detach(self) -> None:
        git(["checkout", "-q", "--detach"], self.work)

    def start(self, name: str, base: str | None = None) -> None:
        """The branch of a unit, cut from `base`, else from the goal branch's tip on origin (main's before a first unit)."""
        git(["fetch", "-q", "origin"], self.work)
        git(["checkout", "-q", "-B", name, base or (f"origin/{GOAL}" if self.remote() else "origin/main")], self.work)

    def pusher(self, onto: str | None = None) -> Path:
        """Another clone of origin, which pushes as someone else would; on a branch cut from `onto` (a ref of origin) if asked."""
        other = self.root / "other"
        git(["clone", "-q", str(self.origin), str(other)], self.root)
        git(["config", "user.email", "o@example.com"], other)
        git(["config", "user.name", "O"], other)
        if onto:
            git(["checkout", "-q", "-B", "theirs", f"origin/{onto}"], other)
        return other

    def push_by_hand(self, name: str = "theirs.txt", subject: str = "feat(#38): by hand") -> str:
        """Someone else pushes a commit to the goal branch, past the door: its sha."""
        other = self.pusher(onto=GOAL)
        (other / name).write_text("not the unit's\n")
        git(["add", name], other)
        git(["commit", "-q", "-m", subject], other)
        git(["push", "-q", "origin", f"HEAD:refs/heads/{GOAL}"], other)
        return git(["rev-parse", "HEAD"], other)

    def run(self, *args, script=None, env=None):
        child = clean_env({**self.stub.env(), "TMPDIR": str(self.tmpdir), **(env or {})})
        if self.inproc:
            self.memory = Memory(self.stub, child, cwd=self.work, world=getattr(self, "world", None))
            if self.on_push:
                answer = self.memory.run

                def run(argv, **kw):
                    if "push" in argv and self.on_push:
                        action, self.on_push = self.on_push, None
                        action()
                    return answer(argv, **kw)
                self.memory.run = run
            return run_door(pr_open, args, self.memory)
        return subprocess.run(["bash", script or str(_REPO_ROOT / "scripts" / "pr-open.sh"), *args], cwd=self.work,
                              capture_output=True, text=True, env=child)

    def publish(self, *extra, env=None):
        # A unit covers a line of the goal issue; most cases do not care which.
        covers = () if "--covers" in extra or "--amend" in extra else ("--covers", CHECKLIST[0])
        return self.run(ISSUE, "--msg-file", str(self.msg), "--suite", "12 passed", "--mutation", "dropped the guard; test_x failed",
                        *covers, *extra, env=env)

    def publish_unit(self, name: str, path: str, cover: int = 0, content: str = "x\n", *extra, base=None, env=None):
        """A unit as the governor runs it: its branch cut from the goal's tip (or `base`), one file staged, published as `name`."""
        self.start(name, base)
        self.stage(path, content)
        self.write_msg(f"feat(#38): {name}\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")
        return self.publish("--covers", CHECKLIST[cover], *extra, env=env)


class Unit:
    """git for pr_open, answered from state: the worktree's branch and what it has staged, the goal branches origin holds and
    their commits, and what the door did (commits made, pushes, resets). What needs a real repository (a conflict, a rebase on a
    moved tip, a lease that fails, danger.py reading real commits) is tested on one (`Lane`)."""

    def __init__(self, plain: Path):
        self.plain = plain  # a directory that is no repository, for the real danger.py to fail in
        self.branch, self.staged, self.ahead, self.touched = "lane", False, 0, []
        self.head, self.new = "1" * 40, 1
        self.goals: dict[str, list[tuple[str, str]]] = {}  # branch on origin -> its commits (sha, message), oldest first
        self.conflict = self.push_fails = False
        self.messages: list[str] = []  # each commit made here, in the throwaway worktree too
        self.pushes: list[list[str]] = []
        self.resets: list[list[str]] = []
        self.calls: list[list[str]] = []
        self.amending, self.amended, self.wt_head, self.pending = False, "", "", ""
        self.made: dict[str, str] = {}  # the commits `git commit-tree` made here (a goal's branch folded into one), by sha
        self.beyond: list[str] = []  # the pyproject.toml files the unit moves beyond their dependency entries

    def sha(self) -> str:
        self.new += 1
        return f"{self.new:040x}"

    def danger_repo(self) -> Path:
        return self.plain

    def tip(self, branch: str) -> str:
        return self.goals[branch][-1][0] if self.goals[branch] else "9" * 40

    def git(self, args: list[str], cwd=None) -> pr_door.Proc:
        self.calls.append(list(args))
        args = list(args)
        while args[:1] == ["-c"]:  # the hooks path every door git carries
            args = args[2:]
        inside = args[:1] == ["-C"]  # the throwaway worktree
        args = args[2:] if inside else args
        ok = pr_door.Proc
        verb = args[0] if args else ""
        if args == ["rev-parse", "--git-common-dir"]:
            return ok(0, ".git\n")
        if verb == "symbolic-ref":
            return ok(0, self.branch + "\n") if self.branch else ok(1)
        if args[:2] == ["diff", "--cached"]:
            return ok(1 if self.staged else 0)
        if args[:2] == ["diff", "--quiet"]:
            return ok(1)
        if verb == "diff":  # --name-only: the paths of the unit's diff
            return ok(0, "".join(f"{path}\0" for path in self.touched))
        if verb == "ls-remote":
            return ok(0, "".join(f"{self.tip(name)}\trefs/heads/{name}\n" for name in self.goals))
        if verb == "log":
            tip = args[-1].rpartition("..")[2]
            return ok(0, "".join(f"{sha}\n{message}\n\0" for commits in self.goals.values() if commits[-1][0] == tip for sha, message in commits))
        if args[:2] == ["rev-list", "--count"]:
            return ok(0, f"{self.ahead}\n")
        if args[:2] == ["rev-parse", "HEAD"]:
            return ok(0, (self.wt_head if inside else self.head) + "\n")
        if verb == "rev-parse" and args[-1].endswith("^{tree}"):
            return ok(0, "7" * 40 + "\n")
        if verb == "commit-tree":
            sha = self.sha()
            self.made[sha] = args[args.index("-m") + 1] + "\n"
            return ok(0, sha + "\n")
        if verb == "commit" and "--amend" in args:
            self.amending, self.amended = True, self.sha()
            self.wt_head, self.pending = self.amended, self.messages[-1]
            return ok(0)
        if verb == "commit":
            self.pending = Path(args[args.index("-F") + 1]).read_text(encoding="utf-8")
            self.messages.append(self.pending)
            self.head, self.staged, self.amending = self.sha(), False, False
            return ok(0)
        if verb == "cherry-pick":
            if self.conflict:
                return ok(1, "CONFLICT (content): Merge conflict\n", "error: could not apply\n")
            self.wt_head = self.sha() if ".." in args[-1] else self.head if "--ff" in args else self.wt_head
            return ok(0)
        if verb == "push":
            self.pushes.append(args)
            goal = args[-1].rpartition("refs/heads/")[2]
            lease = next(a for a in args if a.startswith("--force-with-lease=")).rpartition(":")[2]
            if self.push_fails or lease != (self.tip(goal) if goal in self.goals else ""):
                return ok(1, "", "! [rejected] (stale info)\n")
            units = self.goals.setdefault(goal, [])
            if (folded := args[-1].partition(":")[0]) in self.made:  # the branch folded into one commit
                self.goals[goal] = [(folded, self.made[folded])]
                return ok(0)
            mine = next((i for i, (_, message) in enumerate(units) if pr_open.unit_commit("", message).unit == pr_open.unit_commit("", self.pending).unit), None)
            if self.amending and mine is not None:
                units[mine] = (self.amended, self.pending)
                units[mine + 1:] = [(self.sha(), message) for _, message in units[mine + 1:]]
                if len(units) > mine + 1:
                    units[-1] = (self.wt_head, units[-1][1])
            else:
                units.append((self.wt_head, self.pending))
            return ok(0)
        if verb == "reset":
            self.resets.append(args)
            self.head, self.staged = args[-1], True  # the change is staged again, the head is where it was
            return ok(0)
        if verb == "merge-base":
            return ok(0, "m" * 40 + "\n")
        return ok(0)  # fetch, worktree add / remove / prune


class ScriptedLane(Lane):
    """The worker's clone with no repository: git is answered by `Unit`. Same API as Lane for what the cases below need
    (stage, publish_unit, remote, goal_log ...); a case that reads files or needs a second clone asks for the real one."""

    def __init__(self, tmp_path: Path):
        self.root, self.stub, self.inproc, self.world = tmp_path, Stub(tmp_path), True, Unit(tmp_path)
        self.work, self.origin = tmp_path / "work", None
        self.work.mkdir()
        self.stub.view.write_text(json.dumps({"state": "OPEN", "url": PR_URL, "number": 1}))
        self.tmpdir = tmp_path / "tmp"
        self.tmpdir.mkdir()
        self.memory, self.on_push = None, None
        self.msg = tmp_path / "msg.txt"
        self.write_msg("feat(#38): add a thing\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")

    def stage(self, name="change.txt", content="x\n"):
        world = self.world
        world.touched = ([] if not world.staged else world.touched) + [name]
        world.staged = True

    def commit(self, name):
        self.world.ahead += 1
        self.world.head = self.world.sha()

    def head(self):
        return self.world.head

    def ahead(self) -> int:
        return self.world.ahead

    def remote(self, branch: str = GOAL) -> str | None:
        return self.world.tip(branch) if branch in self.world.goals else None

    def goal_log(self, form: str = "%s") -> list[str]:
        commits = self.world.goals.get(GOAL, [])
        return [{"%H": sha, "%B": message.strip("\n")}.get(form, message.split("\n", 1)[0]) for sha, message in commits]

    def body(self) -> str:
        return self.world.messages[-1].split("\n\n", 1)[1]

    def checkout(self, branch: str) -> None:
        self.world.branch = branch

    def detach(self) -> None:
        self.world.branch = ""

    def start(self, name: str, base: str | None = None) -> None:
        self.world.branch, self.world.staged, self.world.ahead = name, False, 0


DECIDED = ["- the door deletes no branch", r"- keeps `\n`, C:\dir and #12 as typed"]
BODY = """Refs #214

## What Loom now does
- the first checklist line

## Decided
""" + "\n".join(DECIDED) + """

## Decision
Landing: pending (pr-land.sh writes it)

## Verified
pending (pr-land.sh runs the suite on main plus the goal branch)"""
BODY_SIGNALS = BODY  # test_govlog_record.py takes this name from tests/test_pr_doors.py
GOOD_VIEW = {
    "body": BODY,
    "title": "goal(#214): the thing",
    "url": "https://github.com/o/r/pull/7",
    "labels": [],
    "commits": [{"oid": "abc"}],
    "baseRefName": "main",
    "mergeable": "MERGEABLE",
    "statusCheckRollup": [
        {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"__typename": "StatusContext", "context": "ci/x", "state": "SUCCESS"},
    ],
}


def push_commits(work: Path, commits: list[tuple[str, dict[str, str]]]) -> str:
    """Publish a PR head on origin: each commit is (subject, files) on main's tip, in order; the last one's sha."""
    git(["checkout", "-q", "--detach", "main"], work)
    for subject, files in commits:
        for path, text in files.items():
            (work / path).parent.mkdir(parents=True, exist_ok=True)
            (work / path).write_text(text)
        git(["add", *files], work)
        git(["commit", "-q", "-m", subject], work)
    sha = git(["rev-parse", "HEAD"], work)
    git(["push", "-q", "-f", "origin", "HEAD:refs/pull/7/head"], work)
    git(["checkout", "-q", "main"], work)
    return sha


def push_head(work: Path, fail=False, name=None, content="x\n", extra=None, subject="feat(#7): thing") -> str:
    """Publish a one-commit PR head on origin; `fail` plants the file the uv stub fails on, and `extra` maps more paths
    (parents made) to their content."""
    return push_commits(work, [(subject, {name or ("FAIL" if fail else "change.txt"): content, **(extra or {})})])


class Land:
    """A clone of a bare `origin` whose refs/pull/7/head is a commit (or a goal's several) on main; pr-land run as a process or in-process."""

    @staticmethod
    def build(root: Path) -> None:
        _, work = origin_and_clone(root, "g@example.com")
        (work / "tests").mkdir()
        (work / "tests" / "budget.py").write_text(BUDGET_FILE.read_text(encoding="utf-8"))  # main holds the budgets the landing reads
        (work / "pyproject.toml").write_text(MAIN_PYPROJECT)  # ... and the pytest settings
        git(["add", "tests/budget.py", "pyproject.toml"], work)
        git(["commit", "-q", "-m", "init: the budgets"], work)
        git(["push", "-q", "origin", "main"], work)
        (root / "sha").write_text(push_head(work))

    def __init__(self, tmp_path: Path, template: Path, inproc: bool = False):
        self.stub, self.inproc = Stub(tmp_path), inproc
        self.stub.set_issue(body=issue_body(decided=DECIDED))  # the landing reads the goal's Decided lines again
        self.stub.diff.write_text("src/loom/core/loop.py\ntests/test_core_loop.py\n")
        self.origin, self.work = copy_sandbox(template, tmp_path)
        self.uv = tmp_path / "uv-stub"
        self.uv_log = tmp_path / "uv.log"
        if not inproc:
            self.uv.write_text(UV_STUB)
            self.uv.chmod(0o755)
            self.uv_log.write_text("")
        self.tmpdir = tmp_path / "tmp"
        self.tmpdir.mkdir()
        self.sha = (template / "sha").read_text()
        self.memory: Memory | None = None
        self.set_view()

    def push_head(self, fail=False, name=None, content="x\n", extra=None, subject="feat(#7): thing"):
        self.sha = push_head(self.work, fail, name, content, extra, subject)
        self.set_view()

    def push_goal(self, commits: list[tuple[str, dict[str, str]]]):
        """The goal's PR: several unit commits, each (subject, files), on main's tip."""
        self.sha = push_commits(self.work, commits)
        self.set_view(commits=[{"oid": str(n)} for n, _ in enumerate(commits)])

    def advance_main(self, name="other.txt", content="y\n"):
        """Land an unrelated commit on origin's main after the PR was cut."""
        (self.work / name).write_text(content)
        git(["add", name], self.work)
        git(["commit", "-q", "-m", "feat(#8): other"], self.work)
        git(["push", "-q", "origin", "main"], self.work)
        return git(["rev-parse", "HEAD"], self.work)

    def diff_names(self, *names):
        self.stub.diff.write_text("".join(n + "\n" for n in names))

    def set_view(self, **overrides):
        self.stub.view.write_text(json.dumps({**GOOD_VIEW, "headRefOid": self.sha, **overrides}))

    def suite_runs(self) -> list[dict]:
        if self.inproc:
            return self.memory.suites if self.memory else []
        return [json.loads(line) for line in self.uv_log.read_text().splitlines()]

    def env_for(self, env):
        return clean_env({**self.stub.env(), "UV": str(self.uv), "UV_LOG": str(self.uv_log), "TMPDIR": str(self.tmpdir),
                          "VIRTUAL_ENV": "/caller/.venv", **(env or {})})

    def run(self, *args, script=None, cwd=None, env=None, outcome=OUTCOME):
        # `outcome=None` omits --outcome; a caller passing its own wins.
        if outcome is not None and "--outcome" not in args:
            args = (*args, "--outcome", outcome)
        child = self.env_for(env)
        if self.inproc:
            self.memory = Memory(self.stub, child, cwd=cwd or self.work, world=getattr(self, "world", None))
            return run_door(pr_land, args, self.memory)
        return subprocess.run(["bash", script or str(_REPO_ROOT / "scripts" / "pr-land.sh"), *args], cwd=cwd or self.work,
                              capture_output=True, text=True, env=child)


class ScriptedLand(Land):
    """The landing with no repository: git is answered from `Scripted` state. Same API as Land, for the tests that do not
    need git to be real (what holds, flags or lands; the body it writes; the refusals before and around the suite)."""

    def __init__(self, tmp_path: Path):
        self.stub, self.inproc = Stub(tmp_path), True
        self.stub.set_issue(body=issue_body(decided=DECIDED))
        self.stub.diff.write_text("src/loom/core/loop.py\ntests/test_core_loop.py\n")
        self.world = Scripted(tmp_path)
        self.world.main_files |= {name: "" for name in tooling_map.mapped_files()}  # the tests the map names are in the tree
        self.world.main_files["tests/budget.py"] = BUDGET_FILE.read_text(encoding="utf-8")  # the budgets main holds, which the landing reads
        self.world.main_files["pyproject.toml"] = MAIN_PYPROJECT  # ... and the pytest settings it runs the suite by
        self.origin, self.work = None, self.world.work
        self.uv, self.uv_log = tmp_path / "uv-stub", tmp_path / "uv.log"
        self.tmpdir = tmp_path / "tmp"
        self.tmpdir.mkdir()
        self.sha, self.memory = Scripted.SHA, None
        self.set_view()

    def push_head(self, fail=False, name=None, content="x\n", extra=None, subject="feat(#7): thing"):
        name = name or ("FAIL" if fail else "change.txt")
        self.world.pr_files = {name: content, **(extra or {})}
        self.world.subject = subject
        self.set_view()

    def push_goal(self, commits: list[tuple[str, dict[str, str]]]):
        self.world.pr_files = {path: text for _, files in commits for path, text in files.items()}
        self.world.subject, self.world.pr_count = commits[-1][0], len(commits)
        self.set_view(commits=[{"oid": str(n)} for n, _ in enumerate(commits)])

    def advance_main(self, name="other.txt", content="y\n"):
        self.world.main_files[name] = content
        self.world.gained.append(name)
        self.world.tip = self.world.fetch_head = "c" * 40
        return self.world.tip


def land_template_for(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("land-template")
    Land.build(root)
    return root


def lane_template_for(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("lane-template")
    Lane.build(root)
    return root


def worktrees(land) -> list[str]:
    out = git(["worktree", "list", "--porcelain"], land.work)
    return [line for line in out.splitlines() if line.startswith("worktree ")]

