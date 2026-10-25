"""The PR doors as processes: scripts/pr-open.sh and scripts/pr-land.sh, the wrappers that run scripts/pr_open.py and scripts/pr_land.py.

What a process shows and a function does not: the wrapper starts (uv, the caller's `UV` and `GH`, CDPATH), the gh and git
calls happen in order, the temp files and the throwaway worktree go under TMPDIR and are gone on every exit path, a real
`danger.py` and `kinds.py` answer through uv. Every decision is tested in-process, in tests/test_pr_open.py,
tests/test_pr_land.py and tests/test_pr_land_suite.py, against the same stubs (tests/doors.py).

No network: `origin` is a bare repo under `tmp_path`, and `gh` is a stub script (via the doors' `GH` env var) that serves
canned JSON and logs argv.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .doors import (BODY, BODY_SIGNALS, CHECKLIST, DECIDED, GOAL, OUTCOME, PRODUCT_MARK, PR_URL, REAL, Lane, Land, clean_env,
                    git as _git, issue_body, land_template_for, lane_template_for, outcome_text, worktrees as _worktrees)

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import danger  # noqa: E402

_OPEN = _REPO_ROOT / "scripts" / "pr-open.sh"
_LAND = _REPO_ROOT / "scripts" / "pr-land.sh"
_BODY, _BODY_SIGNALS = BODY, BODY_SIGNALS  # test_govlog_record.py takes the landing fixtures from here


def test_every_gate_test_is_classed():
    """A test file that names a script or a hook, or carries the `tooling` marker, pins a gate:
    hollowing it unpins the gate with the gate untouched, so it is how we work. So is a helper such a
    file imports from tests/ (tests/doors.py ...), which does the same from beneath.
    The list is the class table's own (the only one); a new such file fails here until it is added to it."""
    names = {p.name for p in (_REPO_ROOT / "scripts").iterdir() if p.is_file() and not p.name.startswith(".")}
    names |= {p.name for p in (_REPO_ROOT / ".githooks").iterdir() if p.is_file() and not p.name.startswith(".")}
    pins = []
    for path in sorted((_REPO_ROOT / "tests").glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if "mark.tooling" in text or any(name in text for name in names):
            pins.append(f"tests/{path.name}")
    assert pins, "the detection found no gate test: it is broken"
    assert [p for p in pins if p not in danger.GATE_TESTS] == [], "add each to the how-we-work class in scripts/danger.py"
    assert [p for p in danger.GATE_TESTS if not (_REPO_ROOT / p).is_file()] == [], "the class table names a test file that is gone"
    imported = {f"tests/{name}.py" for p in pins
                for name in re.findall(r"^from \.(?: import )?(\w+)", (_REPO_ROOT / p).read_text(encoding="utf-8"), re.M)}
    helpers = sorted(h for h in imported if (_REPO_ROOT / h).is_file() and not h.startswith("tests/test_"))
    # shared product and gate helpers: support.py's gate-relevant changes are caught by the tooling tests it triggers; the three the dev loop's handler test imports are
    # also imported by product tests, which classing them as how we work would hold behind the gates label; so are the fixtures that make a file cheaper
    shared = {"tests/support.py", "tests/children_support.py", "tests/devloop_support.py", "tests/parse_cache.py", "tests/tmp_dirs.py", "tests/one_certificate.py",
              "tests/cheap_spawns.py"}
    assert {"tests/doors.py", *shared} <= set(helpers), "the detection found no helper: it is broken"
    product = (p for p in sorted((_REPO_ROOT / "tests").glob("test_*.py")) if f"tests/{p.name}" not in pins)
    used = {f"tests/{name}.py" for p in product for name in re.findall(r"^from \.(?: import )?(\w+)", p.read_text(encoding="utf-8"), re.M)}
    assert sorted(shared - used) == [], "a shared helper is imported by no product test: class it as how we work in scripts/danger.py"
    assert [h for h in helpers if h not in shared and "how we work" not in danger.touches(h)] == [], "add each helper to the how-we-work class in scripts/danger.py"


@pytest.mark.parametrize("wrapper", [_OPEN, _LAND], ids=["pr-open", "pr-land"])
def test_a_wrapper_is_thin_and_execs(wrapper):
    """The decisions live in Python (tests/test_pr_open.py, tests/test_pr_land.py): a door's shell is a wrapper that execs
    its entry, under 40 lines, and holds no decision of its own."""
    text = wrapper.read_text(encoding="utf-8")
    entry = "pr_open.py" if wrapper == _OPEN else "pr_land.py"
    assert len(text.splitlines()) < 40
    assert f"exec uv run --offline --no-project --python '>=3.11' python \"$HERE/{entry}\" \"$@\"" in text
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "unset CDPATH" in code and not re.search(r"\b(jq|awk|sed|git|mktemp|gh)\b", code)


# --- pr-open.sh ------------------------------------------------------------------


@pytest.fixture(scope="module")
def lane_template(tmp_path_factory) -> Path:
    return lane_template_for(tmp_path_factory)


@pytest.fixture
def lane(tmp_path, lane_template):
    return Lane(tmp_path, lane_template)


def _clean(lane) -> None:
    """The door's temp files and its throwaway worktree are gone on every exit path."""
    assert list(lane.tmpdir.iterdir()) == []
    assert _worktrees(lane) == [f"worktree {lane.work}"]


def test_a_unit_reaches_the_goal_branch(lane):
    """As processes: a unit is published and ticked, a conflicting one is refused leaving nothing behind (no temp file, no
    worktree, the change staged again), and the first is reworked by an --amend that replaces its commit."""
    prefix = _link_scripts(lane.work)  # run from a relative path under a CDPATH, which made `cd` echo its target
    (lane.work / ".git" / "info" / "exclude").write_text(".loom\n")
    lane.start("b")
    lane.stage("shared.txt", "from b\n")
    lane.write_msg("feat(#38): b\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")
    first = lane.run("38", "--msg-file", str(lane.msg), "--suite", "12 passed", "--mutation", "dropped the guard; test_x failed", "--covers", CHECKLIST[1],
                     script=prefix + "pr-open.sh", env=_CDPATH_ENV)
    assert first.returncode == 0, first.stderr
    assert first.stdout.splitlines()[0].startswith("pr-open: published unit 'b' as ")
    assert lane.stub.boxes() == [False, True, False], "the tracker door ticked the covered line, as a process"
    assert lane.goal_log() == ["feat(#38): b"] and lane.remote() == lane.head()
    assert [v for v in lane.stub.verbs() if v[0] in ("pr", "issue")] == [("issue", "view"), ("pr", "list"), ("issue", "view"), ("issue", "edit")], \
        "the issue read, the goal's PRs listed, the issue read again for the tick, then the one box-only edit: no PR is made"
    tip = lane.remote()
    lane.start("a", base="origin/main")
    lane.stage("shared.txt", "from a\n")
    lane.write_msg("feat(#38): a\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")
    refused = lane.publish("--covers", "the first")
    assert refused.returncode != 0 and "does not apply cleanly" in refused.stderr
    assert lane.remote() == tip and lane.stub.boxes() == [False, True, False] and _git(["diff", "--cached", "--name-only"], lane.work) == "shared.txt"
    _clean(lane)
    _git(["checkout", "-q", "-f", "b"], lane.work)  # the refused unit's change is dropped
    lane.stage("fix.txt")
    lane.write_msg("feat(#38): b, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    amended = lane.publish("--amend")
    assert amended.returncode == 0, amended.stderr
    assert amended.stdout.splitlines()[0].startswith("pr-open: amended unit 'b' as ")
    assert lane.remote() != tip and lane.goal_log() == ["feat(#38): b, reworked"] and lane.goal_files() == ["README.md", "fix.txt", "shared.txt"]
    assert ("pr", "create") not in lane.stub.verbs() and ("pr", "edit") not in lane.stub.verbs()
    _clean(lane)




def test_the_gh_stub_fails_on_a_bad_view(lane):
    """A PR whose stored view is not JSON cannot take a body: the write fails, as the Python stub's did, and the
    view is left as it was."""
    lane.stub.view.write_text("not json")
    done = subprocess.run([str(lane.stub.gh), "pr", "create", "--body", "b"], env=clean_env(lane.stub.env()),
                          capture_output=True, text=True)
    assert done.returncode != 0 and PR_URL not in done.stdout
    assert lane.stub.view.read_text() == "not json"




def test_open_makes_the_goal_pr(lane):
    """The wrapper writes the goal's body: three parts, the Decided lines of the issue as typed, and nothing per unit."""
    lane.stub.set_issue(body=issue_body(decided=DECIDED))
    lane.stage("src/a.py")
    assert lane.publish("--covers", "the first", "--covers", "the second", "--covers", "the third").returncode == 0
    result = lane.run("38", "--open", env=REAL)
    assert result.returncode == 0, result.stderr
    assert PR_URL in result.stdout
    (create,) = [c for c in lane.stub.calls() if c[:2] == ["pr", "create"]]
    opts = dict(zip(create[2::2], create[3::2]))
    assert (opts["--base"], opts["--head"]) == ("main", GOAL)
    assert opts["--body"] == (
        "Refs #38\n\n## What Loom now does\n- the first checklist line\n- the second checklist line\n- the third checklist line\n\n"
        "## Decided\n" + "\n".join(DECIDED) + "\n\n## Decision\nLanding: pending (pr-land.sh writes it)\n\n"
        "## Verified\npending (pr-land.sh runs the suite on main plus the goal branch)")


@pytest.mark.parametrize("flag", [["--danger", "3"], ["--ruling", "a ruling"]], ids=["danger", "ruling"])
def test_no_estimate_and_no_size_flag(lane, flag):
    """A guessed number is no input, a size is no gate, a ruling is no part of a unit: the flags are gone, so the door prints its
    usage (which names none of them)."""
    lane.stage()
    before = lane.head()
    result = lane.publish(*flag)
    assert result.returncode == 2 and "usage:" in result.stderr and "--ruling" not in result.stderr
    assert lane.head() == before and lane.remote() is None and not [v for v in lane.stub.verbs() if v[0] == "pr"]


# CDPATH makes `cd` echo its target, so `$(cd "$(dirname "$0")" && pwd)` captured two lines and the danger.py lookup died
# after the push. Only a relative `$0` not starting with `.` consults CDPATH: hence `tools/…`, a symlink standing in for a
# worktree's own `scripts/`.
_CDPATH_ENV = {"CDPATH": "."}


def _link_scripts(where: Path) -> str:
    # `.loom` is on the manifest's allowlist, so the link never counts as a stray file.
    (where / ".loom").symlink_to(_REPO_ROOT / "scripts")
    return ".loom/"


# --- pr-land.sh ------------------------------------------------------------------



@pytest.fixture(scope="module")
def land_template(tmp_path_factory) -> Path:
    return land_template_for(tmp_path_factory)


@pytest.fixture
def land(tmp_path, land_template):
    return Land(tmp_path, land_template)


def _writes(land):
    """Everything the door sent that changes something: the merge, the body, any call of the API (a branch delete)."""
    return [c for c in land.stub.calls()
            if c[:2] in (["pr", "comment"], ["pr", "edit"], ["pr", "merge"]) or (c[0] == "api" and c[1] != "graphql")]


def _body_after(land) -> str:
    (edit,) = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]]
    assert edit[2] == "7" and edit[3] == "--body"
    return edit[4]


def _lines(body: str, section: str) -> list:
    out, inside = [], False
    for line in body.splitlines():
        if line.startswith("## "):
            inside = line == f"## {section}"
        elif inside and line:
            out.append(line)
    return out




# The refusals that leave a worktree and a temp dir to clean, on a real git, and the one that asks kinds.py through uv: each
# ends with no write, no worktree and an empty TMPDIR. (The rest of the refusals are tests/test_pr_land.py's.)
_LAND_REFUSALS = [
    ("suite_fails", lambda l: l.push_head(fail=True), [], "the suite fails on PR #7"),
    ("conflicts_with_main",
     lambda l: (l.push_head(name="README.md", content="pr\n"), l.advance_main("README.md", "main\n")), [], "does not apply cleanly onto main"),
    # ADR 0014: the main checkout holds nothing untracked outside the allowlist.
    ("stray_in_main", lambda l: (l.work / "stray.txt").write_text("x\n"), [],
     "holds untracked or ignored paths outside the allowlist ([tree] in kinds.toml); move each out of the checkout "
     "or delete it:\n  stray.txt"),
]


@pytest.mark.parametrize(("setup", "args", "needle"), [c[1:] for c in _LAND_REFUSALS], ids=[c[0] for c in _LAND_REFUSALS])
def test_pr_land_refusals(land, setup, args, needle):
    if setup:
        setup(land)
    result = land.run("7", *args)
    assert result.returncode != 0
    assert needle in result.stderr, result.stderr
    verbs = land.stub.verbs()
    assert ("pr", "comment") not in verbs
    assert ("pr", "edit") not in verbs
    assert ("pr", "merge") not in verbs
    assert not [c for c in land.stub.calls() if c[0] == "api" and c[1] != "graphql"]
    # Every exit path removes the throwaway worktree and its temp dir.
    assert _worktrees(land) == [f"worktree {land.work}"]
    assert list(land.tmpdir.iterdir()) == []


def _path_with_uv_wrapper(tmp_path: Path, body: str) -> str:
    """PATH with a `uv` first on it: `body` runs, then the real uv gets the same arguments."""
    real = shutil.which("uv")
    assert real, "the doors run under uv"
    bin_dir = tmp_path / "wrapped-bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "uv"
    wrapper.write_text(f"#!/bin/sh\n{body}\nexec '{real}' \"$@\"\n")
    wrapper.chmod(0o755)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


_STRAY_HEADER = ("holds untracked or ignored paths outside the allowlist ([tree] in kinds.toml); "
                 "move each out of the checkout or delete it:\n")


def test_stray_list_leaves_uv_warnings_out(land, tmp_path):
    """uv's warning on stderr is no stray path: the list is kinds.py's stdout, one path a line."""
    (land.work / "stray.txt").write_text("x\n")
    path = _path_with_uv_wrapper(tmp_path, "case \"$*\" in *untracked*) echo 'WARN `--no-project` was provided, but no project was found' >&2;; esac")
    result = land.run("7", env={"PATH": path})
    assert result.returncode != 0
    assert _STRAY_HEADER + "  stray.txt\n" in result.stderr, result.stderr
    assert "WARN" not in result.stderr, result.stderr
    assert list(land.tmpdir.iterdir()) == []






def test_squash_merge_deletes_no_branch(land):
    """As a process: the reads, then the squash merge (the PR's title, the body as the landing leaves it, pinned to the head), then
    that body written to the PR; no branch is deleted, local or remote, and no comment is made."""
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    body = _body_after(land)
    assert [w[:2] for w in _writes(land)] == [["pr", "merge"], ["pr", "edit"]]
    assert _writes(land)[0] == ["pr", "merge", "7", "--squash", "--subject", "goal(#214): the thing", "--body", body, "--match-head-commit", land.sha]
    assert _lines(body, "Verified")[0].endswith(f". {OUTCOME} tooling=- product=1.5") and "Landing: pending" not in body
    assert "--rebase" not in "".join(map(str, land.stub.calls())) and not [c for c in land.stub.calls() if c[0] == "api" and c[1] != "graphql"]
    assert ("pr", "comment") not in land.stub.verbs(), "the outcome is in the body, not a comment"
    assert len(land.suite_runs()) == 1, "the suite ran through the caller's uv, which `uv run` overwrites in the wrapper's own"
    ordered = [v for v in land.stub.verbs() if v in (("pr", "diff"), ("pr", "view"), ("pr", "edit"), ("pr", "merge"))]
    assert ordered == [("pr", "diff"), ("pr", "view"), ("pr", "merge"), ("pr", "edit")], "the reads, then the two writes, in order"


def test_a_hold_prints_the_squash_command(land):
    """As a process: a hold merges nothing, writes the description beside the governor log and prints the maintainer's command,
    which a shell reads back as the squash of this PR under its title, from that file, pinned to the head."""
    land.stub.outcome.write_text(outcome_text(holds=[("b", "raises the tooling budget from 170 s to 200 s")]))
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert ("pr", "merge") not in land.stub.verbs()
    described = land.stub.govlog.parent / "landing-o-r-7.md"
    assert described.read_text() == _body_after(land)
    (command,) = [line.strip() for line in result.stdout.splitlines() if line.strip().startswith("gh pr merge")]
    assert shlex.split(command) == ["gh", "pr", "merge", "7", "-R", "o/r", "--squash", "--subject", "goal(#214): the thing",
                                    "--body-file", str(described), "--match-head-commit", land.sha]


def test_pr_land_no_checks_after_suite(land):
    # Actions is off, so no checks are reported; the local suite on the exact head SHA is the gate, run in a throwaway worktree, not the cwd.
    land.set_view(statusCheckRollup=[])
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert f"suite green on {land.sha}" in result.stdout
    assert "3 passed" in result.stdout
    (run,) = land.suite_runs()
    argv = run["argv"]  # main's pytest settings, a file outside the tree, come first (tests/test_pr_land_suite.py reads what is in it)
    assert argv[:4] == ["run", "--offline", "pytest", "-c"] and Path(argv[4]).name == "pytest-main.toml" and argv[5:] == ["--rootdir", ".", "-q", "-m", PRODUCT_MARK]
    assert run["parent"] == _git(["rev-parse", "main"], land.work)
    assert Path(run["cwd"]).resolve().parent.parent == land.tmpdir.resolve()
    assert run["venv"] is None, "the caller's venv must not leak into the head's run"
    assert [c for c in land.stub.calls() if c[:2] == ["pr", "merge"]][0][-2:] == ["--match-head-commit", land.sha]
    assert _worktrees(land) == [f"worktree {land.work}"]
    assert list(land.tmpdir.iterdir()) == []


def test_a_process_suite_gets_no_door_uv(land):
    """As a process: the wrapper passes the suite's runner to the door as DOOR_UV, and the suite the door starts runs without it."""
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    (run,) = land.suite_runs()
    assert run["door_uv"] is None




def test_pr_land_lands_under_cdpath(land):
    prefix = _link_scripts(land.work)
    (land.work / ".git" / "info" / "exclude").write_text(".loom\n")
    result = land.run("7", script=prefix + "pr-land.sh", env=_CDPATH_ENV)
    assert result.returncode == 0, result.stderr
    assert ("pr", "merge") in land.stub.verbs()


def test_pr_land_holds_an_oauth_scope(land):
    """New access (an OAuth scope or a signing setting added to a file that is no test) is a decision question, and the
    host it names a review trigger: the real danger.py, run through uv by the wrapper, reads the diff itself, end to end."""
    land.push_head(extra={"connectors/adapters/gmail/src/loom_adapter_gmail/auth.py": "scopes = ['https://www.googleapis.com/auth/gmail.readonly']\n"})
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    assert "held for the maintainer" in result.stdout
    questions = _lines(_body_after(land), "Decision")
    assert questions and all(q.startswith("Hold e: it ") and q.endswith("auth.py.") for q in questions), questions
    assert "  triggers: " in result.stdout and "outside host" in result.stdout, "the trigger is the governor's to read"
    assert ("pr", "merge") not in land.stub.verbs()


def test_a_landing_records_its_cpu(land):
    """Through the wrapper: the figure of the suite's own `suite:` line is in the Outcome the body keeps, and in the file
    beside the governor log that the next landing's delta reads."""
    land.diff_names("src/loom/core/loop.py", "tests/conftest.py")  # a path every tooling test leans on: the whole group runs
    result = land.run("7", env={"STUB_CPU": "41.26", "STUB_CPU_TOOLING": "12.3"})
    assert result.returncode == 0, result.stderr
    assert _lines(_body_after(land), "Verified")[0].endswith(f". {OUTCOME} tooling=12.3 product=41.3")
    (entry,) = [json.loads(line) for line in (land.stub.govlog.parent / "landing-cpu.jsonl").read_text().splitlines()]
    assert (entry["product"], entry["tooling"], entry["pr"], entry["head"]) == (41.26, 12.3, 7, land.sha)



