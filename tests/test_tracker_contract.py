"""Regression coverage for the tracker door, the one door to the tracker. Its decisions live in `scripts/tracker.py`
and run here in process (`tracker.main` against the stub `gh` below, whose every call is logged); `scripts/tracker.sh`
is a wrapper, and only what the process boundary proves runs as one (marked `tooling`): the wrapper and the gh
calls it forwards, that the door needs no temp file, and the guard's own. `create` and `lint` take a type (a goal,
or a milestone), and each type keeps its own checks; the caps on what is open at once are read from GitHub.

The independence check is the interesting one. It mechanizes "the tracker holds areas; units are the lead's
decomposition": an issue whose DoD cannot be verified without another open issue is a slice, not a work item, and a
tracker full of slices is one where nothing closes until nearly everything does. Two traps are pinned because both
made a check silently pass everything while looking correct (a no-match `grep` exits 1 and `set -e` killed the
lint; awk's `IGNORECASE` is a gawk extension that BSD awk ignores, so `## DoD` never matched), and a third because a
match could read as none (`printf | grep -q` under pipefail). A guard that cannot fail is worse than no guard, so
these are tested against known-bad input, not just known-good.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TRACKER_SH = _REPO_ROOT / "scripts" / "tracker.sh"
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import tracker  # noqa: E402

process = pytest.mark.tooling  # a case that runs a file of scripts/ as a process (tests/tooling.py)

# A goal issue's six sections (the checklist's heading states the proof for its lines).
_SHAPE = (
    "## Why\n{why}\n\n## Rules that must hold\n- A rule.\n\n"
    "## Checklist (each line's proof: a test that fails without it)\n{checklist}\n\n"
    "## Tricky cases to test\n- A case.\n\n## Never\n- A thing.\n\n## Done\n{done}\n"
)
_MINIMAL = _SHAPE.format(why="Because.", checklist="- [ ] one", done="The command exits zero.")
_MINIMAL_WORDS = len(_MINIMAL.split())

# A Why long enough (>=200 chars, tracker.py's WHY_MIN) to clear the thin-Why
# lint on its own, for tests that assert "no warning at all" and would
# otherwise be confounded by _MINIMAL's deliberately short Why.
_LONG_WHY = (
    "Mid-run, the maintainer read the tracker cold and could not see the "
    "story behind a unit: what happened, and what breaks without it. A body "
    "written as a work order instead of history costs a cold reader the "
    "context every time."
)
assert len(_LONG_WHY) >= 200
_HEALTHY = _SHAPE.format(why=_LONG_WHY, checklist="- [ ] one", done="Exits zero.")


def _environ(env: dict | None) -> dict:
    return {k: v for k, v in {**os.environ, **(env or {})}.items() if v is not None}  # None unsets


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    """The door in process: its status and what it wrote to each stream, as a process would have."""
    out, err = io.StringIO(), io.StringIO()
    code = tracker.main([str(a) for a in args], _environ(env), out, err)
    return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())


def _wrapper(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    """The wrapper as a process: a case that uses this carries `process`."""
    return subprocess.run(["bash", str(_TRACKER_SH), *args], capture_output=True, text=True, cwd=_REPO_ROOT,
                          env=_environ(env))


def _lint(tmp_path: Path, body: str, kind: str = "goal", **env: str) -> subprocess.CompletedProcess:
    f = tmp_path / "body.md"
    f.write_text(body, encoding="utf-8")
    return _run(["lint", kind, str(f)], env)


# A stub `gh` standing in for the network: every invocation's first line is appended to
# $FAKE_GH_LOG so a test can assert on the exact call shape. `gh api graphql` serves the
# thread JSON in $FAKE_GH_THREAD (see `_thread_file`), or an unedited issue, and keeps its
# whole query in $FAKE_GH_LOG.query; a write (`issue create|edit|comment|close`) is only logged.
# A milestone PATCH answers its number (the path's last part). What is open on GitHub is the JSON list in $FAKE_GH_OPEN_ISSUES (what `gh issue list` serves: issues
# only, as the real one does) and $FAKE_GH_OPEN_MILESTONES (the milestones endpoint); a pull request
# would be $FAKE_GH_OPEN_PRS, which no cap may read. A call whose line starts with $FAKE_GH_FAIL fails with
# $FAKE_GH_FAIL_MSG on stderr (after it is logged), so a read can break halfway through a command, and one that starts
# with $FAKE_GH_HANG never answers (5 s, then it ends: a door with no bound on a read fails the case). `gh issue view`
# serves the labels JSON in $FAKE_GH_VIEW, or an issue with none.
_FAKE_GH_SCRIPT = """
log="${FAKE_GH_LOG:?FAKE_GH_LOG not set}"
first="$*"
printf '%s\\n' "${first%%$'\\n'*}" >> "$log"
if [ -n "${FAKE_GH_FAIL:-}" ] && [[ "$first" == "$FAKE_GH_FAIL"* ]]; then
    echo "${FAKE_GH_FAIL_MSG:-gh: HTTP 502}" >&2
    exit 1
fi
if [ -n "${FAKE_GH_HANG:-}" ] && [[ "$first" == "$FAKE_GH_HANG"* ]]; then exec sleep 5; fi
case "$1" in
repo)
    echo "${FAKE_GH_REPO:-acme/widgets}"
    ;;
api)
    shift
    if [ "$1" = "--method" ]; then shift 2; fi
    path="$1"
    case "$path" in
    graphql)
        printf '%s' "$*" > "$log.query"
        if [ -n "${FAKE_GH_THREAD:-}" ]; then
            cat "$FAKE_GH_THREAD"
        else
            printf '{"data":{"repository":{"issueOrPullRequest":{"__typename":"Issue","body":"old body","userContentEdits":{"totalCount":0,"nodes":[]}}}}}\\n'
        fi
        if [ -n "${FAKE_GH_STDERR_NOTICE:-}" ]; then
            echo "A new release of gh is available" >&2
        fi
        ;;
    */milestones)
        if [ -n "${FAKE_GH_POST_ERR:-}" ]; then
            echo "${FAKE_GH_POST_ERR}" >&2
            exit 1
        fi
        echo "${FAKE_GH_MILESTONE_NUM:-5}"
        ;;
    */milestones?state=open*)
        if [ -n "${FAKE_GH_STDERR_NOTICE:-}" ]; then
            echo "A new release of gh is available" >&2
        fi
        echo "${FAKE_GH_OPEN_MILESTONES:-[]}"
        ;;
    */milestones/*)
        if [ -n "${FAKE_GH_PATCH_ERR:-}" ]; then
            echo "${FAKE_GH_PATCH_ERR}" >&2
            exit 1
        fi
        echo "${path##*/}"
        ;;
    *)
        echo "fake gh: unexpected api call: $path" >&2
        exit 9
        ;;
    esac
    ;;
issue)
    shift
    if [ "$1" = "create" ]; then
        for a in "$@"; do
            case "$a" in
            --parent|--standalone|--tracker|--no-milestone)
                echo "fake gh: unexpected flag leaked through: $a" >&2
                exit 9
                ;;
            esac
        done
        if [ -n "${FAKE_GH_CREATE_ERR:-}" ]; then
            echo "${FAKE_GH_CREATE_ERR}" >&2
            exit 1
        fi
        echo "https://github.com/${FAKE_GH_REPO:-acme/widgets}/issues/${FAKE_GH_CREATED_NUM:-99}"
    elif [ "$1" = "list" ]; then
        # Print stderr notice if requested (simulates gh announcements).
        if [ -n "${FAKE_GH_STDERR_NOTICE:-}" ]; then
            echo "A new release of gh is available" >&2
        fi
        echo "${FAKE_GH_OPEN_ISSUES:-[]}"
    elif [ "$1" = "view" ]; then
        if [ -n "${FAKE_GH_VIEW+x}" ]; then printf '%s\\n' "$FAKE_GH_VIEW"; else printf '{"labels":[]}\\n'; fi
    fi
    ;;
pr)
    echo "${FAKE_GH_OPEN_PRS:-[]}"
    ;;
esac
"""


def _open(*titles: str) -> str:
    """The JSON list gh serves for what is open: one entry a title, numbered from 1."""
    return json.dumps([{"number": n, "title": t} for n, t in enumerate(titles, 1)])


def _goals(count: int) -> str:
    return _open(*(f"Open goal {n}" for n in range(1, count + 1)))


def _revisions(original: str, edits) -> list[dict]:
    """`userContentEdits.nodes` as GitHub serves them: newest first, and once there is any
    edit the original revision is a node of its own (one `gh pr edit` reads totalCount 2)."""
    return [{"diff": text} for text in (*edits, original)] if edits else []


def _thread_file(tmp_path: Path, *, body: str = "old body", edits=(),
                 total_edits: int | None = None, kind: str = "Issue",
                 original: str = "created body") -> str:
    """The thread JSON `gh api graphql` returns, written under tmp_path.

    `edits` are the body's real edits, newest first, each the whole body as of that edit
    (GitHub's `diff`), `original` the body as created, which GitHub lists too.
    """
    nodes = _revisions(original, edits)
    data = {"data": {"repository": {"issueOrPullRequest": {
        "__typename": kind, "body": body,
        "userContentEdits": {"totalCount": len(nodes) if total_edits is None else total_edits,
                             "nodes": nodes}}}}}
    f = tmp_path / "thread.json"
    f.write_text(json.dumps(data), encoding="utf-8")
    return str(f)


def _fake_gh_env(tmp_path: Path, **extra: str) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/bash\nset -euo pipefail\n" + _FAKE_GH_SCRIPT, encoding="utf-8")  # (no `env` in front of it: a second program to start for every call)
    gh.chmod(0o755)
    log = tmp_path / "calls.log"
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_GH_LOG": str(log), "GH": str(gh)}  # (named in full: `spawn_without_fork` starts it without a fork)
    env.update(extra)
    return env


def test_minimal_body_passes(tmp_path):
    r = _lint(tmp_path, _MINIMAL)
    assert r.returncode == 0, r.stderr
    assert "passes the contract" in r.stdout


def _without(heading: str) -> str:
    """_HEALTHY with the section that opens at `heading` left out."""
    head, _, rest = _HEALTHY.partition(heading)
    return head + rest.partition("\n\n")[2]


@pytest.mark.parametrize("missing", ["## Why", "## Rules that must hold", "## Checklist", "## Tricky cases to test",
                                     "## Never", "## Done"])
def test_required_sections_are_enforced(tmp_path, missing):
    r = _lint(tmp_path, _without(missing))
    assert r.returncode != 0
    assert f"missing required section(s): '{missing}'" in r.stderr


def test_the_old_shape_is_not_a_goal(tmp_path):
    r = _lint(tmp_path, "## Why\nBecause.\n\n## Scope\nA thing.\n\n## DoD\nThe command exits zero.\n")
    assert r.returncode != 0
    for name in ("Rules that must hold", "Checklist", "Tricky cases to test", "Never", "Done"):
        assert f"'## {name}'" in r.stderr


# --- the checklist: task-list lines, each with its proof ---------------------------------------

_CHECKLIST = "## Checklist{heading}\n{lines}\n"


@pytest.mark.parametrize("heading, lines, ok, needle", [
    (" (each line's proof: a test that fails without it)", "- [ ] one\n- [x] two", True, ""),
    ("", "- [ ] one: proof, a test that fails without it\n- [x] two, proof: test_two", True, ""),
    ("", "- [ ] one: proof, test_one\n- [ ] two says nothing", False, "a checklist line states no proof: '- [ ] two says nothing'"),
    ("", "- [ ] one", False, "a checklist line states no proof: '- [ ] one'"),
    (" (each line's proof: a test)", "just prose, no box", False, "holds no task-list line"),
    (" (each line's proof: a test)", "", False, "holds no task-list line"),
], ids=["heading states it", "each line states it", "one line lacks it", "none states it", "prose only", "empty"])
def test_a_checklist_states_its_proof(tmp_path, heading, lines, ok, needle):
    body = _HEALTHY.replace(_HEALTHY[_HEALTHY.index("## Checklist"):_HEALTHY.index("## Tricky cases")],
                            _CHECKLIST.format(heading=heading, lines=lines) + "\n")
    r = _lint(tmp_path, body)
    assert (r.returncode == 0) is ok, r.stderr
    assert needle in r.stderr


def test_the_shape_is_the_briefs(tmp_path):
    """The goal brief that set this contract is itself a goal issue: its labels, as headings."""
    brief = ("## Why\nThe maintainer merges unread.\n\n## Rules that must hold\n- A run keeps resuming.\n\n"
             "## Checklist (each line's proof: a test that fails without it)\n1. not a box\n- [ ] the cap goes\n\n"
             "## Tricky cases to test\n- A lock left by a killed suite.\n\n## Never\n- Touch the approval floor.\n\n"
             "## Done\n- The full suite, run alone.\n")
    assert _lint(tmp_path, brief).returncode == 0


# --- the shape: whole `##` headings outside fences, sections that say something, a word of proof ---

# The three goals the new repo opens with, as the governor files them (genesis-texts.md): real bodies,
# not the shapes above. A lint that refuses them, or passes what they are not, is not the contract.
_GOALS = {
    "app_drives_loom": """## Why
Loom's API reads cycles and approves or rejects proposals, but takes no commands: an app can't
start a cycle or hand Loom data except by embedding its loop. Oka needs both to run checks on real
mail, and the dev loop needs the same write path.

## Rules that must hold
- A command takes the same path in-process and over HTTP, and nothing it sends skips validate,
  approve, execute.
- A repeated command (same key) returns the first result: one cycle per command.
- An observation is acknowledged only once stored; a resend is a no-op.
- The keystone (id, timestamp, type) is never model-sourced; an extracted value missing from its
  source text is refused and its record held.

## Checklist (proof: a test that fails without it)
- [ ] Run a cycle now; a command while one runs is refused, naming the running cycle.
- [ ] Add observations, acknowledged after storage.
- [ ] A tombstoned key its source yields again spends no extraction call.
- [ ] Gmail on a real mailbox (the maintainer runs it): a one-sender query returns only that sender; a restart adds nothing; the raw-record iterator and `aclose` hold.
- [ ] Oka's re-pin: a new build installed over the old store keeps every purchase (Oka's test, on the phone).

## Tricky cases to test
A command during a running cycle; a cycle failing midway; a resend after a timeout; an extracted
value found only in a quoted reply; a token revoked mid-fetch; host and HTTP transports agreeing.

## Never
Bypass the gate; schedule itself (DESIGN.md §5); put Oka-specific code in core.

## Done
Suite green; a guided walkthrough: Oka runs a check through Loom's API on real mail. Only counts
leave the phone.

## Open
Observations through an adapter's declared push `route`, or a generic endpoint. No schema change
otherwise.
""",
    "dev_loop": """## Why
The routine runs by hand. As a bundle, Loom's gate decides landing, its audit log records why, and
Claude Code codes.

## Rules that must hold
- Nothing lands except through Loom's gate; how-we-work, schema and decision-text changes need the
  maintainer (`human`), never `auto`.
- Claude Code acts only in its worktree; Loom sees the brief going in and the staged change coming
  out; landing is Loom's capability, never the session's.
- Every spawn, review, bounce, landing and hold is a row in Loom's audit log; govlog retires.
- Nothing is ranked; harm stays an estimate.

## Checklist (proof: a test that fails without it)
- [ ] Adapters: GitHub (PRs, labels, issues), git (worktrees, staged trees), the suite's results.
- [ ] Objective: a goal's open checklist lines reach zero; terminal objectives (done, reopened) go live.
- [ ] Capabilities: start a worker (Claude Code in a worktree, its session kept for bounces), one reviewer per PR, bounce, land (pr-land's rules as its condition), hold.
- [ ] Claude Code as the model for judgment calls (the `claude-cli` transport).
- [ ] The `loom` Claude Code plugin: an MCP server over Loom's API, hooks sending session events as observations, the routine's skills.
- [ ] Workers and reviewers as children (`agents:`) or as capabilities: decided with the maintainer in this spec before code.

## Tricky cases to test
A session lost mid-task resumes; two workers on one file; a held PR approved from the plugin
mid-cycle; usage limits mid-wave; a PR merged outside Loom.

## Never
Loom changing its own gates; a worker landing its own work; `auto` on a dangerous capability.

## Done
A guided walkthrough: a goal's wave runs from the bundle; two workers, one reviewer per PR, one PR
landed by Loom's gate, one held PR approved from the plugin; every decision in Loom's log.
""",
    "schema_settles": """## Why
At release the bundle format is promised stable, yet part of it loads only to be refused. Each
reserved part is built or removed, and every field is audited.

## Rules that must hold
- No field loads only to be refused: each is honored or absent.
- Each change is named here, entry by entry, approved before code; schema changes are named in
  the spec.
- A bundle setting a removed field is refused with a reason naming what replaced it.
- The language stays domain-neutral.

## Checklist (proof: a test that fails without it)
- [ ] `inference.provider` is a fixed list of the providers Loom has.
- [ ] `trigger.interval` goes from poll adapters; `goal.evaluate_every` is the one cadence.
- [ ] Decided entry by entry, built or removed: three memory kinds and cold embeddings; output modes `native` and `grammar`; the NER extractor; capability `reference` and `secret_ref`; storage `secret_ref`; audit `archive_after` and per-surface erasure (ADR 0008 §3 changes with them).
- [ ] The per-field audit: runtime handling, origin, neutrality, overlap.
- [ ] `schema_version` bumps, with a migration note (ADR 0002).

## Tricky cases to test
Old bundles setting removed fields; every example bundle and Oka's; the regenerated schema doc.

## Never
A field that validates and does nothing; a domain-specific field in core.

## Done
`docs/schema.md`'s "Refused at load" section is empty; suite green; the maintainer approves the
final schema doc.
""",
}
_SECTIONS = ["Why", "Rules that must hold", "Checklist", "Tricky cases to test", "Never", "Done"]


def _drop(body: str, section: str) -> str:
    """`body` without the section that opens at `## <section>`."""
    start = body.index(f"## {section}")
    end = body.find("\n## ", start + 1)
    return body[:start] + (body[end + 1:] if end >= 0 else "")


@pytest.mark.parametrize("goal", _GOALS)
def test_a_real_goal_passes(tmp_path, goal):
    r = _lint(tmp_path, _GOALS[goal])
    assert r.returncode == 0, r.stderr
    assert "passes the contract" in r.stdout


@pytest.mark.parametrize("section", _SECTIONS)
@pytest.mark.parametrize("goal", _GOALS)
def test_a_real_goal_needs_its_sections(tmp_path, goal, section):
    r = _lint(tmp_path, _drop(_GOALS[goal], section))
    assert r.returncode != 0
    assert f"missing required section(s): '## {section}'" in r.stderr


@pytest.mark.parametrize("goal", _GOALS)
def test_a_real_goal_needs_its_proof(tmp_path, goal):
    """The goals state their proof once, in the Checklist heading: a heading that states none leaves each
    line to carry its own."""
    body = _GOALS[goal].replace("(proof: a test that fails without it)", "(no proof yet)")
    assert body != _GOALS[goal]
    r = _lint(tmp_path, body)
    assert r.returncode != 0 and "a checklist line states no proof: '- [ ] " in r.stderr


@pytest.mark.parametrize("heading", ["## Whydah", "## Neverland", "## Doneness", "## Checklists", "### Never", "# Never",
                                     "##Never", "## The Never"], ids=lambda h: h.replace(" ", "_"))
def test_a_heading_is_matched_whole(tmp_path, heading):
    """`## Never` is a heading of exactly two `#` and the whole name; what only starts or contains it is not."""
    section = "Never" if "Never" in heading else "Done" if "Done" in heading else "Checklist" if "Check" in heading else "Why"
    body = _HEALTHY.replace(f"## {section}", heading, 1)
    r = _lint(tmp_path, body)
    assert r.returncode != 0 and f"missing required section(s): '## {section}'" in r.stderr, r.stderr


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_a_fenced_heading_is_no_heading(tmp_path, fence):
    """A heading shown in a code example is text: it is not the section, and it ends none."""
    shown = f"{fence}\n## Never\n- an example\n{fence}\n"
    r = _lint(tmp_path, _drop(_HEALTHY, "Never") + shown)
    assert r.returncode != 0 and "missing required section(s): '## Never'" in r.stderr
    kept = _HEALTHY.replace("## Never\n", "## Never\n" + shown)
    assert _lint(tmp_path, kept).returncode == 0, "a heading in a fence ends no section: Never keeps its text"


def test_a_fence_ends_with_its_own_mark(tmp_path):
    """A shorter or different mark does not close the fence, so the heading after it is still fenced."""
    body = _drop(_HEALTHY, "Never") + "````\n```\n## Never\n- text\n````\n"
    r = _lint(tmp_path, body)
    assert r.returncode != 0 and "missing required section(s): '## Never'" in r.stderr
    other = _drop(_HEALTHY, "Never") + "```\n~~~\n## Never\n- text\n```\n"
    assert "missing required section(s): '## Never'" in _lint(tmp_path, other).stderr
    closed = _drop(_HEALTHY, "Never") + "```\ncode\n```\n## Never\n- a thing.\n"
    assert _lint(tmp_path, closed).returncode == 0


@pytest.mark.parametrize("section", ["Why", "Rules that must hold", "Tricky cases to test", "Never", "Done"])
@pytest.mark.parametrize("filler", ["", "\n  \n", "- \n", "1. \n", "---\n", "<!-- fill in -->\n", "* [ ]\n", "- [x]\n"],
                         ids=["bare", "blank", "empty bullet", "empty number", "rule", "comment", "empty box", "ticked box"])
def test_a_bare_heading_says_nothing(tmp_path, section, filler):
    """Each section states something. Done and Why are read through the same door as the others."""
    start = _HEALTHY.index(f"## {section}")
    end = _HEALTHY.find("\n\n", start)
    body = _HEALTHY[:start] + f"## {section}\n" + filler + (_HEALTHY[end:] if end >= 0 else "")
    r = _lint(tmp_path, body)
    assert r.returncode != 0 and f"state nothing: '## {section}'" in r.stderr, r.stderr


def test_a_fence_alone_says_something(tmp_path):
    body = _HEALTHY.replace("## Never\n- A thing.", "## Never\n```\nrm -rf the worktree\n```")
    assert _lint(tmp_path, body).returncode == 0


def test_a_heading_may_end_in_a_colon(tmp_path):
    assert _lint(tmp_path, _HEALTHY.replace("## Why\n", "## Why:\n").replace("## Done\n", "## Done:\n")).returncode == 0


def test_a_reference_in_a_fence_still_binds(tmp_path):
    """A reference is a reference wherever the section shows it: fenced text is not read as a heading, only that."""
    done = _lint(tmp_path, _HEALTHY.replace("Exits zero.", "```\nafter #12\n```"))
    assert done.returncode != 0 and "## Done references another issue: #12" in done.stderr
    open_ = _lint(tmp_path, _HEALTHY + "\n## Open\n```\nafter #12\n```\n")
    assert open_.returncode == 0 and "## Open references another issue: #12" in open_.stderr


def test_text_in_any_script_says_something(tmp_path):
    assert _lint(tmp_path, _HEALTHY.replace("- A thing.", "- 日本語")).returncode == 0


def test_a_subheading_ends_no_section(tmp_path):
    """Only `## ` ends a section: a `###` heading inside Done is part of it, so its references still bind."""
    assert _lint(tmp_path, _HEALTHY.replace("## Never\n- A thing.", "## Never\n### Anything\n- A thing.")).returncode == 0
    r = _lint(tmp_path, _HEALTHY.replace("Exits zero.", "Exits zero.\n### Detail\nNeeds #12."))
    assert r.returncode != 0 and "## Done references another issue: #12" in r.stderr


@pytest.mark.parametrize("heading", [" (no proof yet)", " (proof: none)", " (without proof)", " (waterproof)", " (proofs)",
                                     " (missing proof)", " (proof: TBD)", ""],
                         ids=["no proof", "proof none", "without", "waterproof", "proofs", "missing", "tbd", "bare"])
def test_a_heading_without_the_word_proof(tmp_path, heading):
    """Only the whole word covers the lines, and not as a denial: otherwise each line carries its own."""
    body = _HEALTHY.replace(" (each line's proof: a test that fails without it)", heading)
    r = _lint(tmp_path, body)
    assert r.returncode != 0 and "a checklist line states no proof: '- [ ] one'" in r.stderr, r.stderr
    own = body.replace("- [ ] one", "- [ ] one, proof: test_one")
    assert _lint(tmp_path, own).returncode == 0, "a line may carry its own proof"


@pytest.mark.parametrize("line", ["- [ ] a waterproof seal", "- [ ] no proof for this", "- [ ] without proof", "- [ ] the proofs"],
                         ids=["waterproof", "no proof", "without proof", "proofs"])
def test_a_line_without_the_word_proof(tmp_path, line):
    body = _HEALTHY.replace(" (each line's proof: a test that fails without it)", "").replace("- [ ] one", line)
    r = _lint(tmp_path, body)
    assert r.returncode != 0 and f"a checklist line states no proof: '{line}'" in r.stderr, r.stderr


_WRAPPED = "## Checklist\n{items}\n\n## Tricky cases to test"


def _checklist(tmp_path, items: str) -> subprocess.CompletedProcess:
    start, end = _HEALTHY.index("## Checklist"), _HEALTHY.index("## Tricky cases to test")
    return _lint(tmp_path, _HEALTHY[:start] + _WRAPPED.format(items=items) + _HEALTHY[end + len("## Tricky cases to test"):])


def test_a_wrapped_task_line_is_one_item(tmp_path):
    """A task line wraps; the proof on a line under it counts for it, and only for it."""
    wrapped = "- [ ] the cap goes, held by a\n  test that fails without it: proof is test_cap\n- [ ] two\n  stated on a second line, proof: test_two"
    assert _checklist(tmp_path, wrapped).returncode == 0
    nested = "- [ ] the cap goes\n  - proof: test_cap\n- [x] two\n  1. proof: test_two"
    assert _checklist(tmp_path, nested).returncode == 0
    r = _checklist(tmp_path, "- [ ] one\n  proof: test_one\n- [ ] two says nothing\n  and wraps")
    assert r.returncode != 0 and "a checklist line states no proof: '- [ ] two says nothing'" in r.stderr
    after_blank = _checklist(tmp_path, "- [ ] one\n\nproof: test_one, but a paragraph away")
    assert after_blank.returncode != 0 and "states no proof: '- [ ] one'" in after_blank.stderr
    sibling = _checklist(tmp_path, "- [ ] one\n- proof: test_one, but a bullet of its own")
    assert sibling.returncode != 0 and "states no proof: '- [ ] one'" in sibling.stderr


@pytest.mark.parametrize("bullet", ["-", "*", "+"])
def test_every_bullet_makes_a_task_line(tmp_path, bullet):
    """GitHub counts `-`, `*` and `+` task lines alike, and so does the lint; a plain bullet is not one."""
    items = f"{bullet} [ ] one, proof: test_one\n  {bullet} [x] nested, proof: test_nested"
    assert _checklist(tmp_path, items).returncode == 0
    r = _checklist(tmp_path, f"{bullet} one, proof: test_one")
    assert r.returncode != 0 and "holds no task-list line" in r.stderr


def test_definition_of_done_is_done(tmp_path):
    """The longer name is the same section: it satisfies the contract and its references are refused."""
    body = _HEALTHY.replace("## Done", "## Definition of done")
    assert _lint(tmp_path, body).returncode == 0
    r = _lint(tmp_path, body.replace("Exits zero.", "Exits zero after #12."))
    assert r.returncode != 0 and "## Done references another issue: #12" in r.stderr
    r = _lint(tmp_path, body.replace("Exits zero.", ""))
    assert r.returncode != 0 and "state nothing: '## Done'" in r.stderr


def test_crlf_bodies_are_read(tmp_path):
    """A body edited in a browser may arrive with CRLF: the same headings, boxes and proof."""
    assert _lint(tmp_path, _HEALTHY.replace("\n", "\r\n")).returncode == 0


def test_ephemeral_carrier_refused(tmp_path):
    """A run dies; a tracked pointer to one dangles from the day it is written."""
    r = _lint(tmp_path, _MINIMAL + "\nSee docs/briefs/some-run/notes.md\n")
    assert r.returncode != 0
    assert "ephemeral carrier" in r.stderr


def test_body_cap_counts_words(tmp_path):
    # 400 words pass, 401 refuse, however long the words are.
    ok = _lint(tmp_path, _MINIMAL + "word " * (400 - _MINIMAL_WORDS))
    assert ok.returncode == 0, ok.stderr
    assert "400/400 words" in ok.stdout
    r = _lint(tmp_path, _MINIMAL + "word " * (401 - _MINIMAL_WORDS))
    assert r.returncode != 0
    assert "body is 401 words, cap is 400" in r.stderr
    assert _lint(tmp_path, _MINIMAL + "x" * 4000).returncode == 0, "characters are not the cap"


def test_a_word_is_ascii_whitespace_split(tmp_path):
    """The word is the hook's and the doors': 2000 words joined by NO-BREAK SPACEs (which the UTF-8
    `wc -w` of macOS splits on) are one, whatever the locale."""
    text = _MINIMAL + " ".join(["w"] * 2000)
    for locale in ("C", "en_US.UTF-8"):
        r = _lint(tmp_path, text, LC_ALL=locale)
        assert r.returncode == 0, (locale, r.stderr)
        assert f"{_MINIMAL_WORDS + 1}/400 words" in r.stdout


# --- the independence check -------------------------------------------------

def test_dod_other_issue_refused(tmp_path):
    r = _lint(tmp_path, _SHAPE.format(why="Because.", checklist="- [ ] one", done="Green once #12 lands."))
    assert r.returncode != 0, "a Done that depends on another issue must refuse"
    assert "## Done references another issue: #12" in r.stderr
    assert "#12" in r.stderr
    assert "independently observable" in r.stderr


def test_dod_check_lowercase_heading(tmp_path):
    """`## Done`, `## done`, `## Definition of Done` must all be found."""
    for heading in ("## Done", "## done", "## Definition of Done"):
        body = _SHAPE.format(why="Because.", checklist="- [ ] one", done="Needs #12.").replace("## Done", heading)
        r = _lint(tmp_path, body)
        assert r.returncode != 0, f"heading {heading!r} was not matched"


def test_open_section_ref_warns_passes(tmp_path):
    """Usually the same question wearing two hats — but occasionally honest."""
    body = _HEALTHY + "\n## Open\nDepends on #12.\n"
    r = _lint(tmp_path, body)
    assert r.returncode == 0, "an Open cross-reference warns, it does not block"
    assert "WARNING" in r.stderr
    assert "#12" in r.stderr


def test_why_and_scope_may_reference_freely(tmp_path):
    """Context and non-goals legitimately name neighbours; only Done/Open bind."""
    body = _SHAPE.format(why=f"Unlike #12, this is about the other thing. {_LONG_WHY}",
                         checklist="- [ ] one", done="Exits zero.").replace("- A thing.", "- Everything #13 covers.")
    r = _lint(tmp_path, body)
    assert r.returncode == 0, r.stderr
    assert "WARNING" not in r.stderr


def test_clean_body_produces_no_warning(tmp_path):
    """Guards that cry wolf get ignored; silence on a good body is the contract.

    Uses _HEALTHY, not _MINIMAL: _MINIMAL's Why ("Because.") is deliberately
    thin and is exactly what the new thin-Why lint (below) should warn on —
    asserting "no warning" against it would conflate the two checks.
    """
    r = _lint(tmp_path, _HEALTHY)
    assert r.returncode == 0
    assert "WARNING" not in r.stderr


# --- the thin-Why lint -------------------------------------------

def test_lint_warns_on_thin_why(tmp_path):
    """`## Why` under ~200 chars warns — thin-history smell, never a refusal."""
    r = _lint(tmp_path, _MINIMAL)
    assert r.returncode == 0, r.stderr
    assert "WARNING" in r.stderr
    assert "## Why is 8 chars" in r.stderr


def test_lint_silent_on_healthy_why(tmp_path):
    r = _lint(tmp_path, _HEALTHY)
    assert r.returncode == 0
    assert "WARNING" not in r.stderr


# --- one kind of issue only: a declared goal's goal issue ---------------------------------
# A finding or follow-up is a checklist line on its goal issue. Each refusal is
# asserted to stop before anything reaches gh, so loosening one fails.

def _body_file(tmp_path: Path, text: str = _HEALTHY) -> Path:
    body = tmp_path / "body.md"
    body.write_text(text, encoding="utf-8")
    return body


def test_bare_create_refused(tmp_path):
    body = _body_file(tmp_path)
    env = _fake_gh_env(tmp_path)
    r = _run(["create", "goal", "--title", "t", "--body-file", str(body)], env=env)
    assert r.returncode != 0
    assert "an issue is a declared goal's goal issue: --milestone <theme>" in r.stderr
    assert "checklist line on the goal issue" in r.stderr
    assert not _calls(tmp_path), "nothing may reach gh after a refusal"


def test_create_milestone_is_a_goal_issue(tmp_path):
    body = _body_file(tmp_path)
    env = _fake_gh_env(tmp_path, FAKE_GH_CREATED_NUM="99")
    r = _run(["create", "goal", "--title", "t", "--body-file", str(body), "--milestone", "A theme"], env=env)
    assert r.returncode == 0, r.stderr
    assert "issues/99" in r.stdout
    assert [c for c in _calls(tmp_path) if c.startswith("issue create")]


@pytest.mark.parametrize("extra, needle", [
    (["--tracker"], "--tracker is gone: there is one kind of issue"),
    (["--tracker", "--milestone", "A theme"], "--tracker is gone"),
    (["--parent", "3", "--milestone", "A theme"], "--parent is gone"),
    (["--standalone"], "--standalone is gone"),
    (["--milestone"], "--milestone takes a milestone title"),
    (["--milestone", "A theme", "--no-milestone"], "--milestone and --no-milestone exclude each other"),
    (["--no-milestone", "--milestone", "A theme"], "--milestone and --no-milestone exclude each other"),
], ids=["tracker", "tracker with milestone", "parent", "standalone", "milestone without title", "both flags",
        "both flags, reversed"])
def test_create_refusals_reach_no_gh(tmp_path, extra, needle):
    body = _body_file(tmp_path)
    env = _fake_gh_env(tmp_path)
    r = _run(["create", "goal", "--title", "t", "--body-file", str(body), *extra], env=env)
    assert r.returncode != 0
    assert needle in r.stderr
    assert not _calls(tmp_path), "nothing may reach gh after a refusal"


def test_create_goal_lints_before_gh(tmp_path):
    """`create goal` runs the goal-body lint first (what `lint goal` says): a body missing a section is refused, and gh is
    never called, not even to read what is open."""
    body = _body_file(tmp_path, _without("## Never"))
    r = _run(["create", "goal", "--title", "t", "--body-file", str(body), "--milestone", _GOAL], env=_fake_gh_env(tmp_path))
    assert r.returncode != 0
    assert "missing required section(s): '## Never'" in r.stderr
    assert not _calls(tmp_path), "nothing may reach gh after a refusal"


def test_link_is_not_a_subcommand():
    r = _run(["link", "5", "3"])
    assert r.returncode == 2 and "usage" in r.stderr


# `create`, `lint`, `edit` and `close` take a type right after the verb (edit and close: a goal unless it says
# milestone); every other verb takes none. A mistake is refused with a usage line of what the verb does take
# (one line a form), and before anything reaches gh.
_USAGE_LINES = 11  # the whole usage: one line a form
_TYPES = ["create takes a type: goal or milestone", "tracker.sh create goal", "tracker.sh create milestone"]
_LINT = ["lint takes a type: goal or milestone", "goal <file>", "milestone <file>"]


@pytest.mark.parametrize("args, lines, needles", [
    (["create"], 2, _TYPES),
    (["create", "widget", "--title", "t"], 2, _TYPES),
    (["create", "--title", "t", "--body-file", "f", "--milestone", "A"], 2, _TYPES),
    (["create", "milestone", "--title", "t", "--body-file", "f", "--milestone", "A"], 2,
     ["create milestone takes only --title and --body-file", "tracker.sh create milestone"]),
    (["lint", "body.md"], 2, _LINT),
    (["lint", "widget", "body.md"], 2, _LINT),
    (["lint", "goal"], 2, ["goal <file>"]),
    (["edit", "milestone"], 2, ["tracker.sh edit", "milestone <title>"]),
    (["edit", "milestone", "T", "--bogus", "x"], 2, ["edit milestone takes only --body-file and --title"]),
    (["close", "milestone"], 2, ["tracker.sh close", "milestone <title>"]),
    (["close", "milestone", "A", "B"], 2, ["milestone <title>"]),
    (["edits", "goal", "7"], 1, ["edits takes no type", "tracker.sh edits"]),
    (["move", "goal", "7", "X"], 1, ["move takes no type", "tracker.sh move"]),
    (["stale", "milestone"], 1, ["stale takes no type", "tracker.sh stale"]),
    (["milestone", "7", "X"], _USAGE_LINES, ["tracker.sh move"]),
    (["milestone" "-new", "T", "--body-file", "f"], _USAGE_LINES, ["tracker.sh create milestone"]),  # retired, spelled in pieces
], ids=["create bare", "create, unknown type", "create, the old grammar", "create milestone, a flag it lacks", "lint, the old grammar",
        "lint, unknown type", "lint goal, no file", "edit milestone, bare", "edit milestone, a flag it lacks", "close milestone, bare",
        "close milestone, two titles", "edits goal", "move goal", "stale milestone",
        "the old milestone verb", "the old milestone creator"])
def test_a_type_is_taken_or_refused(tmp_path, args, lines, needles):
    r = _run(args, env=_fake_gh_env(tmp_path))
    assert r.returncode == 2 and "usage:" in r.stderr, r.stderr
    assert r.stderr.count("\n  tracker.sh ") == lines, r.stderr
    for needle in needles:
        assert needle in r.stderr
    assert not _calls(tmp_path)


@pytest.mark.parametrize("title, ok", [("t" * 60, True), ("t" * 61, False)], ids=["60", "61"])
def test_title_cap_boundary(tmp_path, title, ok):
    body = _body_file(tmp_path)
    env = _fake_gh_env(tmp_path)
    r = _run(["create", "goal", "--title", title, "--body-file", str(body), "--milestone", "A theme"], env=env)
    assert (r.returncode == 0) is ok, r.stderr
    if not ok:
        assert "title is 61 characters, cap is 60" in r.stderr
        assert not _calls(tmp_path)


@pytest.mark.parametrize("spelling", [["-t", "short"], ["--title=short"]], ids=["-t", "--title="])
def test_title_spellings_refused(tmp_path, spelling):
    body = _body_file(tmp_path)
    env = _fake_gh_env(tmp_path)
    r = _run(["create", "goal", "--body-file", str(body), "--milestone", "A theme", *spelling], env=env)
    assert r.returncode != 0 and "use --title <t>" in r.stderr
    assert not _calls(tmp_path)


def test_create_needs_a_title(tmp_path):
    body = _body_file(tmp_path)
    r = _run(["create", "goal", "--body-file", str(body), "--milestone", "A theme"], env=_fake_gh_env(tmp_path))
    assert r.returncode != 0 and "--title is required" in r.stderr
    assert not _calls(tmp_path)


# --- the verbs of the door --------------------------------------------------------------------
# The guard denies raw milestone writes, so these subcommands are the only
# path; each test asserts the forwarded call, so dropping the option fails.

_GOAL = "Public and honest"  # a milestone's title
# The markers a milestone's text carries (`_MILESTONE_MARKERS` in the door): 8 words.
_MARKERS = "**Open:** The first goal. **Next:** The goal after."
_MILESTONE_BODY = ("A stranger's clone runs the demo keylessly; this theme holds the goals that get it there.\n\n"
                   + _MARKERS + "\n")


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _posts(tmp_path: Path) -> list[str]:
    """The milestones POSTed: the reads of `gh api` are not."""
    return [c for c in _calls(tmp_path) if c.startswith("api --method POST")]


def test_create_forwards_milestone_to_gh(tmp_path):
    body = tmp_path / "body.md"
    body.write_text(_HEALTHY, encoding="utf-8")
    env = _fake_gh_env(tmp_path)
    r = _run(["create", "goal", "--title", "t", "--body-file", str(body), "--milestone", _GOAL], env=env)
    assert r.returncode == 0, r.stderr
    creates = [c for c in _calls(tmp_path) if c.startswith("issue create")]
    assert len(creates) == 1
    assert f"--milestone {_GOAL}" in creates[0]


def test_create_forwards_the_gates_label(tmp_path):
    """A goal that may change how we work is filed with `--label gates`; the door passes the label to gh untouched
    (the PR door reads it on the goal), and a goal filed without it carries none."""
    body = tmp_path / "body.md"
    body.write_text(_HEALTHY, encoding="utf-8")
    env = _fake_gh_env(tmp_path)
    base = ["create", "goal", "--title", "t", "--body-file", str(body), "--milestone", _GOAL]
    assert _run([*base, "--label", "gates"], env=env).returncode == 0
    assert _run(base, env=env).returncode == 0
    first, second = [c for c in _calls(tmp_path) if c.startswith("issue create")]
    assert "--label gates" in first and "--label" not in second


def test_no_milestone_files_outside_any(tmp_path):
    """`--no-milestone` is the deliberate way to file a goal outside a theme: gh gets everything else as it came and
    nothing of the flag (the stub gh refuses a `--no-milestone`), so the goal carries no milestone."""
    body = _body_file(tmp_path)
    r = _run(["create", "goal", "--title", "t", "--no-milestone", "--body-file", str(body), "--label", "gates"],
             env=_fake_gh_env(tmp_path))
    assert r.returncode == 0, r.stderr
    assert [c for c in _calls(tmp_path) if c.startswith("issue create")] == [
        f"issue create --title t --body-file {body} --label gates"]


def test_a_closed_milestone_is_ghs_refusal(tmp_path):
    """The door keeps no list of milestones to check a theme against: a theme GitHub will not take (a closed one)
    is gh's refusal, surfaced as it came, after one attempt to create the goal."""
    body = _body_file(tmp_path)
    env = _fake_gh_env(tmp_path, FAKE_GH_CREATE_ERR="could not add to milestone 'Done theme': 'Done theme' not found")
    r = _run(["create", "goal", "--title", "t", "--body-file", str(body), "--milestone", "Done theme"], env=env)
    assert r.returncode != 0 and "'Done theme' not found" in r.stderr
    assert len([c for c in _calls(tmp_path) if c.startswith("issue create")]) == 1


def test_move_moves_existing_issue(tmp_path):
    r = _run(["move", "12", _GOAL], env=_fake_gh_env(tmp_path))
    assert r.returncode == 0, r.stderr
    assert f"#12 moved into milestone '{_GOAL}'" in r.stdout
    assert _calls(tmp_path) == [f"issue edit 12 --milestone {_GOAL}"], "the one call: nothing is counted first"


@pytest.mark.parametrize("args, needle", [
    (["move", "abc", _GOAL], "expected an issue number"),
    (["move", "12", ""], "must be non-empty"),
])
def test_move_bad_args_before_gh(tmp_path, args, needle):
    env = _fake_gh_env(tmp_path)
    r = _run(args, env=env)
    assert r.returncode != 0
    assert needle in r.stderr
    assert not _calls(tmp_path)


def test_create_milestone_posts_title_desc(tmp_path):
    body = tmp_path / "goal.md"
    body.write_text(_MILESTONE_BODY, encoding="utf-8")
    env = _fake_gh_env(tmp_path, FAKE_GH_MILESTONE_NUM="3")
    r = _run(["create", "milestone", "--title", _GOAL, "--body-file", str(body)], env=env)
    assert r.returncode == 0, r.stderr
    assert f"milestone #3 '{_GOAL}' created" in r.stdout
    posts = _posts(tmp_path)
    assert len(posts) == 1
    assert "--method POST repos/acme/widgets/milestones" in posts[0]
    assert f"title={_GOAL}" in posts[0]
    assert f"description=@{body}" in posts[0]


def _create_milestone(tmp_path: Path, text: str, **env: str) -> subprocess.CompletedProcess:
    f = tmp_path / "goal.md"
    f.write_text(text, encoding="utf-8")
    return _run(["create", "milestone", "--title", _GOAL, "--body-file", str(f)], env=_fake_gh_env(tmp_path, **env))


def test_milestone_cap_counts_words(tmp_path):
    """500 words pass, 501 refuse, the markers counted as words; characters are not the cap, and no pointer is required."""
    pad = 500 - len(_MARKERS.split())
    ok = _create_milestone(tmp_path, _MARKERS + " word" * pad)
    assert ok.returncode == 0, ok.stderr
    assert _posts(tmp_path), "500 words reach gh"
    (tmp_path / "over").mkdir()
    r = _create_milestone(tmp_path / "over", _MARKERS + " word" * (pad + 1))
    assert r.returncode != 0
    assert "milestone description is 501 words, cap is 500" in r.stderr
    assert not _calls(tmp_path / "over"), "nothing reaches gh over the cap"
    (tmp_path / "long").mkdir()
    assert _create_milestone(tmp_path / "long", _MARKERS + " " + "x" * 4000).returncode == 0, "characters are not the cap"


def test_create_milestone_ephemeral_pointer(tmp_path):
    r = _create_milestone(tmp_path, _MILESTONE_BODY + "See docs/briefs/run/x.md for the theme.\n")
    assert r.returncode != 0 and "ephemeral carrier" in r.stderr
    assert not _calls(tmp_path)


def test_create_milestone_api_error_verbatim(tmp_path):
    body = tmp_path / "goal.md"
    body.write_text(_MILESTONE_BODY, encoding="utf-8")
    env = _fake_gh_env(tmp_path, FAKE_GH_POST_ERR="Validation Failed: already_exists")
    r = _run(["create", "milestone", "--title", _GOAL, "--body-file", str(body)], env=env)
    assert r.returncode != 0
    assert "already_exists" in r.stderr


# --- a milestone's text: judged whole, each problem with where its thing belongs ------------------
# The two milestones the new repo opens with, as the governor files them: real texts, not the shapes below.
_REAL_MILESTONES = {
    "loom_builds_loom": """Loom's own development runs as a Loom bundle, and then it builds apps. Today a governor session
runs the routine by hand: it briefs workers, reviews by area, lands by rules, and keeps a log. In
this theme Loom runs that routine itself: its gate decides what lands and what waits for the
maintainer, its audit log records every decision, and Claude Code does the coding. It ends when
the dev loop builds an app (Oka's next goals, the Anki tutor) and runs for weeks with nothing the
maintainer judges wrong.

**Open:** The dev loop on Claude Code. **Next:** the dev loop builds an app.
""",
    "release": """What it takes to hand Loom to the maintainer and a few people: `pip install` (it needs
`cel-python-loom` published) plus the Mac app; a bundle format promised stable; proof by Oka, then
by the dev loop building an app.

**Open:** An app drives Loom through its API, on real data. **Next:** The schema settles; then
packaging (the `loom-framework` distribution and one thin `loom` command, proven equivalent when
installed); then the Loom app (one app with a catalog of panels; Mac at release, iPhone after Oka;
the iOS build of RE2 so `matches()` agrees with the desktop; the agent proposes setting changes and
only the user approves, declines or silences them).

**Not yet in a goal:** retry records set aside, through source re-delivery, once failures justify it;
notification delivery to vendors as an open protocol, when a goal needs notifications; for the
paper, prompt and answer statistics paired with the goal margin, and hidden-state statistics from
a local model (both off by default); the apple-fm provider dry-runs a bundle's schema mapping at
build time and falls back, so a mis-mapped schema can't fail a cycle on the device.
""",
}
_PASSING = {
    "the markers on one line": _MILESTONE_BODY,
    "text under each marker": "The theme.\n\n**Open:**\nThe dev loop on Claude Code.\n\n**Next:**\nThe dev loop builds an app.\n",
    "a parking list": _MILESTONE_BODY + "**Not yet in a goal:** retry records; a notice protocol.\n",
    "CRLF endings": _MILESTONE_BODY.replace("\n", "\r\n"),
    # a heading, an entity, a URL fragment and a name with a hash are no reference to an issue or a PR
    "no reference": "# The theme\n\n## Done means\n\nSee README.md#install, docs/guide.md#top, &#123; and C#.\n" + _MARKERS + "\n",
}


@pytest.mark.parametrize("text", [*_REAL_MILESTONES.values(), *_PASSING.values()],
                         ids=[f"real {k}" for k in _REAL_MILESTONES] + list(_PASSING))
def test_a_milestone_text_passes(tmp_path, text):
    r = _lint(tmp_path, text, "milestone")
    assert r.returncode == 0, r.stderr
    assert "milestone text passes the contract" in r.stdout and "/500 words" in r.stdout


_MORE = " word" * (500 - len(_MARKERS.split()) + 1)  # the markers and this make 501 words
_REFUSED = {  # a text, how many problems it has, and what each says
    "501 words": (_MARKERS + _MORE, 1, ["milestone description is 501 words, cap is 500", "each goal's spec lives in its goal issue"]),
    "a briefs pointer": (_MILESTONE_BODY + "See docs/briefs/run/x.md.\n", 1, ["body points at docs/briefs/", "ephemeral carrier"]),
    "a dash task": (_MILESTONE_BODY + "- [ ] ship it\n", 1,
                    ["1 task line, the first '- [ ] ship it'", "a checklist belongs in a goal issue, where each line names its proof"]),
    "an indented starred task": (_MILESTONE_BODY + "  * [x] done\n", 1, ["1 task line, the first '* [x] done'"]),
    "a plus task": (_MILESTONE_BODY + "+ [ ] ship it\n", 1, ["1 task line, the first '+ [ ] ship it'"]),
    "a numbered task": (_MILESTONE_BODY + "1. [ ] ship it\n", 1, ["1 task line"]),
    "a number at the start of a line": ("#12 is the first goal.\n" + _MARKERS + "\n", 1,
                                        ["1 issue or PR reference, the first '#12'", "a milestone names its goals by title"]),
    "a number in a sentence": (_MARKERS + " It follows #12.\n", 1, ["the first '#12'"]),
    "a repository's number": ("It follows (owner/repo#12).\n" + _MARKERS + "\n", 1, ["the first 'owner/repo#12'"]),
    "an issue URL": ("See https://github.com/owner/repo/issues/12.\n" + _MARKERS + "\n", 1,
                     ["the first 'github.com/owner/repo/issues/12'"]),
    "a pull URL": ("See https://github.com/owner/repo/pull/7.\n" + _MARKERS + "\n", 1, ["the first 'github.com/owner/repo/pull/7'"]),
    "an empty file": ("", 2, ["'**Open:**' appears 0 times", "'**Next:**' appears 0 times", "followed by the goals open now"]),
    "no Next": ("**Open:** The first goal.\n", 1, ["'**Next:**' appears 0 times"]),
    "Open twice": (_MARKERS + " **Open:** And again.\n", 1, ["'**Open:**' appears 2 times"]),
    "Next twice": (_MARKERS + " **Next:** And again.\n", 1, ["'**Next:**' appears 2 times"]),
    "the parking list twice": (_MILESTONE_BODY + "**Not yet in a goal:** a. **Not yet in a goal:** b.\n", 1,
                               ["'**Not yet in a goal:**' appears 2 times", "at most once"]),
    "Open with nothing after it": ("**Open:**\n**Next:** The goal after.\n", 1,
                                   ["'**Open:**' is followed by no text", "name the goals open now"]),
    "Next last, with nothing after it": ("**Open:** The first goal. **Next:**\n", 1, ["'**Next:**' is followed by no text"]),
    "CRLF, Open with nothing after it": ("**Open:**\r\n**Next:** The goal after.\r\n", 1, ["'**Open:**' is followed by no text"]),
    "a parking list with nothing after it": (_MILESTONE_BODY + "**Not yet in a goal:**\n", 1,
                                             ["'**Not yet in a goal:**' is followed by no text"]),
}


@pytest.mark.parametrize("text, problems, needles", _REFUSED.values(), ids=list(_REFUSED))
def test_a_milestone_text_is_refused(tmp_path, text, problems, needles):
    r = _lint(tmp_path, text, "milestone")
    assert r.returncode == 1 and r.stdout == "", r.stdout
    assert r.stderr.count("\n  - ") == problems, r.stderr
    for needle in needles:
        assert needle in r.stderr


def test_milestone_problems_come_together(tmp_path):
    """Every check speaks in one refusal, each as a line; `create milestone` reads nothing and posts nothing after it."""
    text = "#12 comes first.\n- [ ] a task\nSee docs/briefs/x.md.\n" + "word " * 500
    r = _create_milestone(tmp_path, text)
    assert r.returncode == 1 and r.stderr.count("\n  - ") == 6, r.stderr
    for needle in ("words, cap is 500", "ephemeral carrier", "task line", "issue or PR reference",
                   "'**Open:**' appears 0 times", "'**Next:**' appears 0 times"):
        assert needle in r.stderr
    assert not _calls(tmp_path), "nothing reaches gh"


@pytest.mark.parametrize("open_, ok", [(1, True), (2, False)], ids=["one open", "two open"])
def test_open_milestones_are_capped(tmp_path, open_, ok):
    """`create milestone` reads what is open from GitHub: at 2 it refuses, naming both, and posts nothing."""
    titles = ["Loom builds Loom", "Release, Loom for a few people"][:open_]
    r = _create_milestone(tmp_path, _MILESTONE_BODY, FAKE_GH_OPEN_MILESTONES=_open(*titles), FAKE_GH_MILESTONE_NUM="3")
    assert (r.returncode == 0) is ok, r.stderr
    assert len(_posts(tmp_path)) == int(ok)
    assert any(c.startswith("api repos/acme/widgets/milestones?state=open") for c in _calls(tmp_path))
    if not ok:
        assert "2 open milestones (cap 2 at once)" in r.stderr
        assert all(title in r.stderr for title in titles)


# --- no comments: the subcommand is refused, and a close posts nothing ----------------
# Each refusal asserts nothing reached gh, so a comment door coming back fails a case.

_WRITES = ("issue comment", "issue edit", "issue close", "issue create")


def _writes(tmp_path: Path) -> list[str]:
    return [c for c in _calls(tmp_path) if c.startswith(_WRITES)]


@pytest.mark.parametrize("args", [
    ["comment", "7", "--body-file", "x.md"],
    ["comment", "7", "--body-file", "x.md", "--edit-last"],
    ["comment", "223", "--body-file", "x.md"],
    ["comment"],
], ids=["issue", "edit-last", "pr number", "bare"])
def test_comment_is_refused(tmp_path, args):
    (tmp_path / "x.md").write_text("FINDING: a comment\n", encoding="utf-8")
    r = _run(args, env=_fake_gh_env(tmp_path))
    assert r.returncode == 1
    assert "there are no comments, on an issue or a PR" in r.stderr
    assert "the PR's body through scripts/pr-open.sh" in r.stderr, "it says where the text goes"
    assert not _calls(tmp_path), "nothing reaches gh"


def test_usage_lists_no_comment_door():
    r = _run([])
    assert r.returncode == 2 and "usage" in r.stderr
    assert "comment <number>" not in r.stderr and "--edit-last" not in r.stderr
    assert "tracker.sh edit " in r.stderr, "the neighbouring subcommands stay"


def test_close_posts_no_comment(tmp_path):
    r = _run(["close", "7"], env=_fake_gh_env(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "closed #7" in r.stdout
    assert _writes(tmp_path) == ["issue close 7"]


@pytest.mark.parametrize("args, code, needle", [
    (["close", "7", "--body-file", "why.md"], 2, "usage"),
    (["close"], 2, "usage"),
    (["close", "abc"], 1, "expected an issue number"),
], ids=["with a rationale", "bare", "not a number"])
def test_close_takes_only_a_number(tmp_path, args, code, needle):
    r = _run(args, env=_fake_gh_env(tmp_path))
    assert r.returncode == code and needle in r.stderr
    assert not _calls(tmp_path)


# --- edit: 3 body edits, tick-only edits exempt and verified by diff -----------------

_BOX = _SHAPE.format(why="A history.", checklist="- [ ] one\n- [x] two", done="Exits zero.")
# Three real edits, each changing text (the created body differs from the first).
_TEXT_HISTORY = [_BOX + "c\n", _BOX + "b\n", _BOX + "a\n"]


def _edit(tmp_path: Path, new: str, *, old: str = _BOX, edits=(), **thread):
    body = tmp_path / "new.md"
    body.write_text(new, encoding="utf-8")
    env = _fake_gh_env(tmp_path, FAKE_GH_THREAD=_thread_file(tmp_path, body=old, edits=edits, **thread))
    return _run(["edit", "7", "--body-file", str(body)], env=env), body


def test_edit_below_the_cap_goes_through(tmp_path):
    r, body = _edit(tmp_path, _BOX.replace("A history.", "A longer history."),
                    edits=_TEXT_HISTORY[1:])  # 2 counted edits
    assert r.returncode == 0, r.stderr
    assert _writes(tmp_path) == [f"issue edit 7 --body-file {body}"]


def test_edit_refused_at_three_counted(tmp_path):
    r, _ = _edit(tmp_path, _BOX.replace("A history.", "A longer history."), edits=_TEXT_HISTORY)
    assert r.returncode != 0
    assert "#7's body already took 3 edits (cap 3" in r.stderr
    assert _writes(tmp_path) == []


def test_edit_unchanged_body_refused(tmp_path):
    r, _ = _edit(tmp_path, _BOX + "\n\n")  # trailing blank lines are not a change
    assert r.returncode != 0 and "body is unchanged" in r.stderr
    assert _writes(tmp_path) == []


def test_edit_still_lints_a_real_change(tmp_path):
    text = _BOX + "word " * 400
    r, _ = _edit(tmp_path, text)
    assert r.returncode != 0 and f"body is {len(text.split())} words, cap is 400" in r.stderr
    assert _writes(tmp_path) == []


_STAR = _BOX.replace("- ", "* ")
_TICKS = {
    "tick": (_BOX, _BOX.replace("- [ ] one", "- [x] one"), True),
    "untick": (_BOX, _BOX.replace("- [x] two", "- [ ] two"), True),
    "both ways": (_BOX, _BOX.replace("- [ ] one", "- [x] one").replace("- [x] two", "- [ ] two"), True),
    "star list, capital X": (_STAR, _STAR.replace("* [ ] one", "* [X] one"), True),
    "nested box": (_BOX + "  + [ ] nested\n", _BOX + "  + [x] nested\n", True),
    "trailing blank lines": (_BOX, _BOX.replace("- [ ] one", "- [x] one") + "\n\n", True),
    "crlf": (_BOX, _BOX.replace("- [ ] one", "- [x] one").replace("\n", "\r\n"), True),
    "tick and a word": (_BOX, _BOX.replace("- [ ] one", "- [x] one, again"), False),
    "tick and a space": (_BOX, _BOX.replace("- [ ] one", "- [x]  one"), False),
    "new line": (_BOX, _BOX.replace("- [x] two\n", "- [x] two\n- [ ] three\n"), False),
    "line removed": (_BOX, _BOX.replace("- [x] two\n", ""), False),
    "heading": (_BOX, _BOX.replace("## Why", "## Why (revised)").replace("- [ ] one", "- [x] one"), False),
    "box text mid-line": (_BOX.replace("A history.", "A [ ] history."),
                          _BOX.replace("A history.", "A [x] history."), False),
}


@pytest.mark.parametrize(("old", "new", "ticks_only"), _TICKS.values(), ids=list(_TICKS))
def test_only_boxes_are_tick_only(tmp_path, old, new, ticks_only):
    """With the cap already spent, an edit lands only if it changes nothing but boxes."""
    r, body = _edit(tmp_path, new, old=old, edits=_TEXT_HISTORY)
    assert (r.returncode == 0) is ticks_only, r.stderr
    assert (_writes(tmp_path) == [f"issue edit 7 --body-file {body}"]) is ticks_only
    if ticks_only:
        assert "only task-list boxes change; exempt from the edit cap" in r.stdout
    else:
        assert "already took 3 edits" in r.stderr


def test_tick_skips_a_cap_it_predates(tmp_path):
    """A body written before the caps (here 450 words) can still be ticked."""
    old = _BOX + "word " * 450
    r, _ = _edit(tmp_path, old.replace("- [ ] one", "- [x] one"), old=old, edits=_TEXT_HISTORY)
    assert r.returncode == 0, r.stderr


def _counted(tmp_path: Path, **thread) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    env = _fake_gh_env(tmp_path, FAKE_GH_THREAD=_thread_file(tmp_path, **thread))
    r = _run(["edits", "7", "--count"], env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_counted_edits_skip_ticks(tmp_path):
    ticked = _BOX.replace("- [ ] one", "- [x] one")
    # newest first: a text change, a tick, then the first edit (a text change to the original)
    assert _counted(tmp_path, original=_BOX,
                    edits=[ticked + "y\n", ticked + "z\n", _BOX + "z\n"]) == "2"
    assert _counted(tmp_path / "t", original=_BOX, edits=[_BOX, ticked, _BOX, ticked]) == "0"  # all ticks
    assert _counted(tmp_path / "n", edits=[]) == "0"
    assert _counted(tmp_path / "o", original=_BOX, edits=[_BOX + "z\n"]) == "1"
    assert _counted(tmp_path / "f", original=_BOX, edits=[ticked]) == "0"  # the first, against the original
    # a revision identical to the one before it changed no box: it counts
    assert _counted(tmp_path / "s", original=ticked, edits=[_BOX, _BOX, ticked]) == "2"


def test_a_creation_node_is_not_an_edit(tmp_path):
    """GitHub lists the original once a body is edited at all: one edit reads 2."""
    thread = _thread_file(tmp_path, original=_BOX, edits=[_BOX + "a\n"], kind="PullRequest")
    data = json.loads(Path(thread).read_text(encoding="utf-8"))["data"]["repository"]["issueOrPullRequest"]
    assert data["userContentEdits"]["totalCount"] == 2
    r = _run(["edits", "7"], env=_fake_gh_env(tmp_path, FAKE_GH_THREAD=thread))
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["#7 (PullRequest): body 1 edits, 1 count against the cap of 3"]


def test_counted_edits_include_the_unseen(tmp_path):
    ticked = _BOX.replace("- [ ] one", "- [x] one")
    # 5 nodes in all (4 real edits and the original), only the 3 newest seen: a tick that
    # is exempt, the next edit, and the oldest seen (nothing in view to compare with); the
    # 1 unseen edit counts too, and the unseen original does not: 3
    assert _counted(tmp_path, edits=[_BOX, ticked], total_edits=5) == "3"


def test_edits_summary_line(tmp_path):
    thread = _thread_file(tmp_path, edits=[_BOX + "b\n", _BOX + "a\n"], kind="PullRequest")
    r = _run(["edits", "7"], env=_fake_gh_env(tmp_path, FAKE_GH_THREAD=thread))
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["#7 (PullRequest): body 2 edits, 2 count against the cap of 3"]


def test_the_history_query_reads_no_comments(tmp_path):
    """The thread query asks for the body and its edits and nothing of a comment."""
    assert _run(["edits", "7"], env=_fake_gh_env(tmp_path)).returncode == 0
    query = (tmp_path / "calls.log.query").read_text()
    assert "userContentEdits" in query and "comments" not in query


# --- the thread read `edit` and `edits` share: its failure branches stay pinned -------------------

_NOT_A_THREAD = {"data": {"repository": {"issueOrPullRequest": None}}}


def _edit_or_edits(tmp_path: Path, which: str, **env: str):
    """`edit` (a real body change) or `edits` on issue 7, both reading the thread first."""
    (tmp_path / "new.md").write_text(_BOX.replace("A history.", "A longer history."), encoding="utf-8")
    args = {"edit": ["edit", "7", "--body-file", str(tmp_path / "new.md")], "edits": ["edits", "7", "--count"]}[which]
    return _run(args, env=_fake_gh_env(tmp_path, **env))


@pytest.mark.parametrize("which", ["edit", "edits"])
def test_a_missing_thread_is_refused(tmp_path, which):
    (tmp_path / "gone.json").write_text(json.dumps(_NOT_A_THREAD), encoding="utf-8")
    r = _edit_or_edits(tmp_path, which, FAKE_GH_THREAD=str(tmp_path / "gone.json"))
    assert r.returncode != 0 and "is not an issue or PR in this repo" in r.stderr
    assert _writes(tmp_path) == []


@pytest.mark.parametrize("which", ["edit", "edits"])
def test_an_unreadable_thread_is_refused(tmp_path, which):
    r = _edit_or_edits(tmp_path, which, FAKE_GH_THREAD=str(tmp_path / "no-such-file.json"))
    assert r.returncode != 0 and "could not read #7's edit history" in r.stderr
    assert _writes(tmp_path) == []


def test_gh_notices_on_stderr_are_tolerated(tmp_path):
    """A notice gh prints beside the answer (an upgrade hint) is not part of the thread."""
    thread = _thread_file(tmp_path, body=_BOX)
    r = _edit_or_edits(tmp_path, "edits", FAKE_GH_THREAD=thread, FAKE_GH_STDERR_NOTICE="1")
    assert r.returncode == 0 and r.stdout.strip() == "0", r.stderr
    (tmp_path / "w").mkdir()
    r = _edit_or_edits(tmp_path / "w", "edit", FAKE_GH_THREAD=_thread_file(tmp_path / "w", body=_BOX),
                       FAKE_GH_STDERR_NOTICE="1")
    assert r.returncode == 0, r.stderr
    assert _writes(tmp_path / "w") == [f"issue edit 7 --body-file {tmp_path / 'w' / 'new.md'}"]


def test_edits_reads_the_thread_once(tmp_path):
    env = _fake_gh_env(tmp_path)
    assert _run(["edits", "7"], env=env).returncode == 0
    assert len([c for c in _calls(tmp_path) if c.startswith("api graphql")]) == 1
    assert _writes(tmp_path) == []


@pytest.mark.parametrize("args", [["abc"], ["7", "--nope"], []])
def test_edits_bad_args(tmp_path, args):
    r = _run(["edits", *args], env=_fake_gh_env(tmp_path))
    assert r.returncode != 0
    assert not _calls(tmp_path)


def test_edit_title_cap_and_spellings(tmp_path):
    body = _body_file(tmp_path)
    env = _fake_gh_env(tmp_path)
    for flag, needle in ((["--title", "t" * 61], "title is 61 characters, cap is 60"),
                         (["-t", "short"], "use --title <t>"),
                         (["--title=short"], "use --title <t>")):
        r = _run(["edit", "7", "--body-file", str(body), *flag], env=env)
        assert r.returncode != 0 and needle in r.stderr
    assert not _calls(tmp_path)


# --- a schema goal is filed with `gates`, and an edit adds schema entries only to a goal that has it ---------------------
# A spec names each entry of a schema change under `## Schema`, and a schema change needs the schema doc's gate test, which
# only a goal with the label may change: a goal found out mid-run could not land (the routine, Goals and units).

_ENTRY = "- `Bundle.notify`: a new optional field.\n"
_SCHEMA = _HEALTHY + "\n## Schema\n" + _ENTRY


def _filed(tmp_path: Path, text: str, *flags: str, title: str = "t") -> subprocess.CompletedProcess:
    args = ["create", "goal", "--title", title, "--body-file", str(_body_file(tmp_path, text)), "--milestone", _GOAL, *flags]
    return _run(args, env=_fake_gh_env(tmp_path))


@pytest.mark.parametrize("flags", [["--label", "gates"], ["-l", "gates"], ["--label=gates"], ["-lgates"], ["-l=gates"],
                                   ["--label", "docs,gates"], ["--label=docs,gates"], ["--label", "Gates"],
                                   ["--label", "docs", "--label", "gates"], ["--label", "gateſ"], ["-l", "GATEſ,docs"]],
                         ids=["--label", "-l", "--label=", "-lV", "-l=", "list", "--label= list", "case", "repeated", "long s", "long s, list"])
def test_a_schema_goal_with_gates_is_filed(tmp_path, flags):
    """gh matches a label's name in any case, and Unicode folds a long s to `s`: those read as `gates` here too."""
    r = _filed(tmp_path, _SCHEMA, *flags)
    assert r.returncode == 0, r.stderr
    creates = [c for c in _calls(tmp_path) if c.startswith("issue create")]
    assert len(creates) == 1 and creates[0].endswith(" ".join(flags))


@pytest.mark.parametrize("lead", [["--label", "gates"], ["-lgates"], ["--label=gates"], ["-l=docs,gates"]],
                         ids=["--label", "-lV", "--label=", "-l= list"])
def test_a_leading_label_is_read(tmp_path, lead):
    """The label flag may be the first token: nothing before it, so no earlier flag takes it as its value."""
    args = ["create", "goal", *lead, "--title", "t", "--body-file", str(_body_file(tmp_path, _SCHEMA)), "--milestone", _GOAL]
    r = _run(args, _fake_gh_env(tmp_path))
    assert r.returncode == 0, r.stderr
    assert len([c for c in _calls(tmp_path) if c.startswith("issue create")]) == 1


@pytest.mark.parametrize("args", [
    ["--title", "t", "--body-file", "{body}", "--milestone", "-lgates"], ["--title", "t", "--body-file", "{body}", "--milestone", "--label=gates"],
    ["--title", "t", "--body-file", "{body}", "--milestone", "-l=gates"], ["--title", "t", "--body-file", "-lgates", "--milestone", _GOAL],
    ["--title", "t", "--body-file", "--label=gates", "--milestone", _GOAL],
], ids=["milestone -lV", "milestone --label=", "milestone -l=", "body-file -lV", "body-file --label="])
def test_a_flag_value_is_no_label(tmp_path, monkeypatch, args):
    """What `--body-file` or `--milestone` takes as its value labels nothing, though it reads like a label flag (the
    body file is found by that name in the working folder)."""
    monkeypatch.chdir(tmp_path)
    for name in ("-lgates", "--label=gates"):
        (tmp_path / name).write_text(_SCHEMA, encoding="utf-8")
    body = _body_file(tmp_path, _SCHEMA)
    r = _run(["create", "goal", *(a.replace("{body}", str(body)) for a in args)], _fake_gh_env(tmp_path))
    assert r.returncode == 1 and "## Schema" in r.stderr
    assert not _calls(tmp_path)


def test_dashes_end_the_flags_so_are_refused(tmp_path):
    """After `--` gh reads no flag, so a label there would be none: create and edit refuse the token before gh."""
    r = _filed(tmp_path, _SCHEMA, "--", "--label", "gates")
    assert r.returncode == 1 and "`--` is not taken" in r.stderr
    r, _ = _labelled(tmp_path, "--", "--add-label", "docs")
    assert r.returncode == 1 and "`--` is not taken" in r.stderr
    assert not _calls(tmp_path)


@pytest.mark.parametrize("flags, title", [
    ([], "t"), (["--label", "docs"], "t"), (["--label", "gate,gatesx"], "t"), (["--label", " gates"], "t"), (["--label=docs, gates"], "t"),
    (["--label"], "t"), (["--label", ""], "t"), ([], "-lgates"), (["--label", "docs"], "-l=gates"),
], ids=["none", "other", "near names", "blank before", "list, blank before", "no value", "empty", "title -lV", "title -l="])
def test_a_schema_goal_needs_gates(tmp_path, flags, title):
    """Refused before anything reaches gh, whatever the spelling of a label that is not `gates`; the value of `--title` is no flag."""
    r = _filed(tmp_path, _SCHEMA, *flags, title=title)
    assert r.returncode == 1 and "## Schema" in r.stderr and "--label gates" in r.stderr
    assert not _calls(tmp_path)


@pytest.mark.parametrize("text, entries", [
    (_SCHEMA, True), (_SCHEMA.replace("\n", "\r\n"), True),
    (_HEALTHY + "\n## SCHEMA (the entries)\n" + _ENTRY, True), (_HEALTHY + "\n## Schema:\n" + _ENTRY, True),
    (_HEALTHY + "\n## Schema\n```\nBundle.notify\n```\n", True), (_SCHEMA + "\n## Decided\n- a ruling\n", True),
    (_HEALTHY + "\n## Schema\n", False), (_HEALTHY + "\n## Schema\n\n<!-- later -->\n- \n```yaml\n```\n", False),
    (_HEALTHY + "\n```\n## Schema\n" + _ENTRY + "```\n", False), (_HEALTHY + "\n### Schema\n" + _ENTRY, False),
    (_HEALTHY + "\n## Schema\n\n## Decided\n" + _ENTRY, False), (_HEALTHY, False),
], ids=["entry", "crlf", "case and remark", "colon", "fenced entry", "then Decided", "no entry", "nothing stated", "fenced heading",
        "###", "entry under Decided", "no section"])
def test_the_schema_section_is_read_whole(tmp_path, text, entries):
    """Entries are what a real `## Schema` heading holds that says something; a body without any files as before, labelled or not."""
    assert (_filed(tmp_path, text).returncode == 1) is entries
    assert _lint(tmp_path, text).returncode == 0 and "WARNING" not in _lint(tmp_path, text).stderr


@pytest.mark.parametrize("heading", ["Schema changes", "Schema entries", "The schema", "Schemas", "SCHEMA ENTRIES", "Schemata", "ſchema",
                                     "Ｓchema"],
                         ids=["changes", "entries", "the", "plural", "upper", "schemata", "long s", "fullwidth"])
def test_a_stray_schema_heading_is_refused(tmp_path, heading):
    """A heading that names the schema but is not `## Schema` would hide its entries from the gates check: lint, create (even
    labelled) and an edit refuse it, the edit before any label is read."""
    text = _HEALTHY + f"\n## {heading}\n" + _ENTRY
    for r in (_lint(tmp_path, text), _filed(tmp_path, text, "--label", "gates"), _grown(tmp_path, old=_BOX, new=text)[0]):
        assert r.returncode == 1 and "under '## Schema'" in r.stderr
    assert _writes(tmp_path) == [] and _viewed(tmp_path) == []


def _grown(tmp_path: Path, *, old: str, new: str, **env: str):
    """`edit 7` with `new` over a goal whose body is `old`; `FAKE_GH_VIEW` and the failures are the label read's."""
    body = tmp_path / "new.md"
    body.write_text(new, encoding="utf-8")
    return _run(["edit", "7", "--body-file", str(body)], _fake_gh_env(tmp_path, FAKE_GH_THREAD=_thread_file(tmp_path, body=old), **env)), body


def _viewed(tmp_path: Path) -> list[str]:
    return [c for c in _calls(tmp_path) if c.startswith("issue view")]


_ADDED = _BOX + "\n## Schema\n" + _ENTRY


@pytest.mark.parametrize("old", [_BOX, _BOX + "\n## Schema\n"], ids=["no section", "empty heading"])
def test_an_edit_adding_entries_needs_gates(tmp_path, old):
    """The entry arrives by a later edit, to a goal whose labels GitHub says lack `gates`."""
    r, _ = _grown(tmp_path, old=old, new=_ADDED, FAKE_GH_VIEW=json.dumps({"labels": [{"name": "docs"}]}))
    assert r.returncode == 1 and "#7 lacks 'gates'" in r.stderr and "maintainer adds" in r.stderr
    assert _viewed(tmp_path) == ["issue view 7 --json labels"] and _writes(tmp_path) == []


@pytest.mark.parametrize("view", [{"labels": [{"name": "docs"}, {"name": "gates"}]}, {"labels": [{"name": "Gates"}]}], ids=["gates", "case"])
def test_gates_lets_an_edit_add_entries(tmp_path, view):
    r, body = _grown(tmp_path, old=_ADDED, new=_ADDED.replace("optional", "required") + "- `Bundle.other`: another.\n",
                     FAKE_GH_VIEW=json.dumps(view))
    assert r.returncode == 0, r.stderr
    assert _writes(tmp_path) == [f"issue edit 7 --body-file {body}"]


@pytest.mark.parametrize("new", [_ADDED + "- `Bundle.other`: another.\n", _ADDED.replace("optional", "required")], ids=["second entry", "reworded entry"])
def test_a_second_entry_needs_gates_too(tmp_path, new):
    """The goal holds an entry already and lacks the label: an entry the old body lacks is added all the same."""
    r, _ = _grown(tmp_path, old=_ADDED, new=new, FAKE_GH_VIEW=json.dumps({"labels": []}))
    assert r.returncode == 1 and "#7 lacks 'gates'" in r.stderr
    assert _viewed(tmp_path) == ["issue view 7 --json labels"] and _writes(tmp_path) == []


@pytest.mark.parametrize("old, new", [
    (_ADDED, _ADDED.replace("A history.", "A longer history.")), (_ADDED, _BOX), (_ADDED, _ADDED.replace("- [ ] one", "- [x] one")),
    (_BOX, _BOX + "\n## Schema\n"), (_BOX, _BOX.replace("A history.", "A longer history.")),
], ids=["entries stay", "entries removed", "tick only", "empty heading", "no schema"])
def test_other_edits_read_no_labels(tmp_path, old, new):
    """An edit that adds no entry files as before, with no label read, even on a goal that lacks the label."""
    r, body = _grown(tmp_path, old=old, new=new, FAKE_GH_VIEW=json.dumps({"labels": []}))
    assert r.returncode == 0, r.stderr
    assert _viewed(tmp_path) == [] and _writes(tmp_path) == [f"issue edit 7 --body-file {body}"]


def _labelled(tmp_path: Path, *flags: str):
    """`edit 7` that only ticks a box (the cap and the size lint do not apply to it), with `flags` after it."""
    body = tmp_path / "new.md"
    body.write_text(_BOX.replace("- [ ] one", "- [x] one"), encoding="utf-8")
    env = _fake_gh_env(tmp_path, FAKE_GH_THREAD=_thread_file(tmp_path, body=_BOX))
    return _run(["edit", "7", "--body-file", str(body), *flags], env), body


@pytest.mark.parametrize("flags", [
    ["--add-label", "gates"], ["--add-label=gates"], ["--add-label", "docs,gates"], ["--add-label=gates,docs"], ["--add-label", "GATES"],
    ["--add-label", "Gates"], ["--add-label", '"gates"'], ["--add-label", "docs, gates"], ["--add-label", "docs", "--add-label", "gates"],
    ["--remove-label", "gates"], ["--remove-label=GATES"], ["--remove-label", "docs,gates"], ["--remove-label=docs, gates"],
    ["--add-label", "docs", "--remove-label=gates"], ["--add-label", "gateſ"], ["--remove-label=GATEſ"],
    ["--add-label", "ｇａｔｅｓ"], ["--add-label", "docs,Ｇates"],
], ids=["add", "add=", "add list", "add= list", "add upper", "add title case", "add quoted", "add spaced", "add repeated", "remove",
        "remove= upper", "remove list", "remove= spaced", "add one, remove the other", "long s", "long s upper", "fullwidth", "fullwidth list"])
def test_an_edit_cannot_touch_gates(tmp_path, flags):
    """A label flag that adds or removes `gates` is refused in every spelling gh takes, before anything reaches gh: the
    maintainer does it on GitHub (the routine: only the maintainer adds it later)."""
    r, _ = _labelled(tmp_path, *flags)
    assert r.returncode == 1 and "maintainer's to add or remove, on GitHub" in r.stderr
    assert not _calls(tmp_path)


@pytest.mark.parametrize("flags", [["--add-label", "docs"], ["--add-label=docs,bug"], ["--remove-label", "docs"], ["--add-label", "gatesx"],
                                   ["--add-label=not-gates"], ["--remove-label=gate,gates-old"], ["--add-label", "docs", "--remove-label", "bug"]],
                         ids=["add", "add= list", "remove", "near name", "near name=", "near names", "add and remove"])
def test_other_labels_pass_an_edit(tmp_path, flags):
    """Any other label goes to gh as it came."""
    r, body = _labelled(tmp_path, *flags)
    assert r.returncode == 0, r.stderr
    assert _writes(tmp_path) == [f"issue edit 7 --body-file {body} {' '.join(flags)}"]


@pytest.mark.parametrize("env, needle", [
    ({"FAKE_GH_FAIL": "issue view", "FAKE_GH_FAIL_MSG": "gh: HTTP 502"}, "HTTP 502"),
    ({"FAKE_GH_FAIL": "issue view", "FAKE_GH_FAIL_MSG": "HTTP 401: Bad credentials"}, "Bad credentials"),
    ({"FAKE_GH_FAIL": "issue view", "FAKE_GH_FAIL_MSG": "error connecting to api.github.com"}, "api.github.com"),
    ({"FAKE_GH_HANG": "issue view"}, "timed out after 1s"),
    ({"FAKE_GH_VIEW": '{"labels":[{"name":"gates"}'}, "got '{\"labels\":[{\"name\":\"gates\"}'"), ({"FAKE_GH_VIEW": "not json"}, "got 'not json'"),
    ({"FAKE_GH_VIEW": ""}, "got ''"), ({"FAKE_GH_VIEW": '{"labels":null}'}, "got"), ({"FAKE_GH_VIEW": '["gates"]'}, "got"),
    ({"FAKE_GH_VIEW": '{"labels":["gates"]}'}, "got"), ({"FAKE_GH_VIEW": '{"labels":[{"title":"gates"}]}'}, "got"),
], ids=["gh error", "revoked credential", "network", "timeout", "truncated", "not json", "empty", "null", "list", "names only", "no name"])
def test_an_unreadable_label_list_refuses(tmp_path, monkeypatch, env, needle):
    """The read fails or answers wrongly (even with `gates` in the text): the edit is refused, never a label assumed."""
    monkeypatch.setattr(tracker, "GH_TIMEOUT", 1)
    r, _ = _grown(tmp_path, old=_BOX, new=_ADDED, **env)
    assert r.returncode == 1 and "could not read #7's labels" in r.stderr and needle in r.stderr
    assert _writes(tmp_path) == []


@pytest.mark.parametrize("verb, hang, code, landed", [
    ("edits", "repo view", 1, False), ("edits", "api graphql", 1, False), ("create", "issue list", 1, False),
    ("close", "issue close", 124, True), ("create", "issue create", 124, True), ("edit", "issue edit", 124, True),
    ("milestone", "api --method PATCH", 1, True),
], ids=["repo view", "graphql", "issue list", "close", "create", "edit", "milestone patch"])
def test_a_hung_gh_call_ends(tmp_path, monkeypatch, verb, hang, code, landed):
    """No call of gh waits for ever: it ends at `GH_TIMEOUT`, a read as a refusal and a write with gh's own status 124 (a
    milestone write is refused with the same words), and only a write is said to have maybe landed."""
    monkeypatch.setattr(tracker, "GH_TIMEOUT", 1)
    body, theme = _body_file(tmp_path), tmp_path / "theme.md"
    theme.write_text(_MILESTONE_BODY, encoding="utf-8")
    argv = {"edits": ["edits", "7"], "close": ["close", "7"], "edit": ["edit", "7", "--body-file", str(body)],
            "milestone": ["edit", "milestone", _OPEN[1], "--body-file", str(theme)],
            "create": ["create", "goal", "--title", "t", "--body-file", str(body), "--milestone", _GOAL]}[verb]
    r = _run(argv, _milestones_env(tmp_path, FAKE_GH_HANG=hang))
    assert r.returncode == code and "timed out after 1s" in r.stderr
    assert ("may have landed" in r.stderr) is landed


def test_create_milestone_title_cap(tmp_path):
    f = tmp_path / "goal.md"
    f.write_text(_MILESTONE_BODY, encoding="utf-8")
    r = _run(["create", "milestone", "--title", "t" * 61, "--body-file", str(f)], env=_fake_gh_env(tmp_path))
    assert r.returncode != 0 and "title is 61 characters, cap is 60" in r.stderr
    assert not _calls(tmp_path)


def test_gh_binary_follows_GH(tmp_path):
    """The pr doors set GH to their stub and call tracker.sh for edit counts: it must follow."""
    env = _fake_gh_env(tmp_path)
    fake = Path(env["PATH"].split(":", 1)[0]) / "gh"
    other = tmp_path / "stub-named-otherwise"
    other.write_text(fake.read_text(), encoding="utf-8")
    other.chmod(0o755)
    r = _run(["edits", "7", "--count"], env={"FAKE_GH_LOG": env["FAKE_GH_LOG"], "GH": str(other)})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "0"
    assert any(c.startswith("api graphql") for c in _calls(tmp_path))


def test_gh_is_found_on_path(tmp_path):
    """With no GH named, the door runs the `gh` its PATH finds (the other cases name the stub, to be started the cheap way)."""
    env = _fake_gh_env(tmp_path)
    del env["GH"]
    r = _run(["edits", "7", "--count"], env=env)
    assert r.returncode == 0, r.stderr
    assert any(c.startswith("api graphql") for c in _calls(tmp_path))


# --- editing and closing a milestone: found by its title in one read of the open milestones ----------
_OPEN = ["Loom builds Loom", "Release, Loom for a few people"]  # numbered 1 and 2 by `_open`


def _milestones_env(tmp_path: Path, open_=_OPEN, **env: str) -> dict:
    return _fake_gh_env(tmp_path, FAKE_GH_OPEN_MILESTONES=_open(*open_), **env)


def _patches(tmp_path: Path) -> list[str]:
    return [c for c in _calls(tmp_path) if c.startswith("api --method PATCH")]


@pytest.mark.parametrize("extra, title", [([], None), (["--title", "Release"], "Release")], ids=["text", "text and title"])
def test_edit_milestone_patches(tmp_path, extra, title):
    """The text is PATCHed onto the milestone of that title (number 2), and a new title with it when one is given."""
    f = tmp_path / "theme.md"
    f.write_text(_MILESTONE_BODY, encoding="utf-8")
    r = _run(["edit", "milestone", _OPEN[1], "--body-file", str(f), *extra], env=_milestones_env(tmp_path))
    assert r.returncode == 0, r.stderr
    (patch,) = _patches(tmp_path)
    assert patch.startswith("api --method PATCH repos/acme/widgets/milestones/2 ")
    assert f"description=@{f}" in patch
    assert (f"title={title}" in patch) is (title is not None)
    assert f"milestone #2 '{title or _OPEN[1]}' edited" in r.stdout


@pytest.mark.parametrize("title, text, extra, open_, read, needles", [
    (_OPEN[0], "- [ ] a task\n", [], _OPEN, False, ["task line", "'**Open:**' appears 0 times"]),
    (_OPEN[0], _MILESTONE_BODY, ["--title", "t" * 61], _OPEN, False, ["title is 61 characters, cap is 60"]),
    (_OPEN[0], None, [], _OPEN, False, ["--body-file is required"]),
    ("No such theme", _MILESTONE_BODY, [], _OPEN, True, ["no open milestone is titled 'No such theme'", *_OPEN]),
    ("No such theme", _MILESTONE_BODY, [], [], True, ["no open milestone is titled", "(none)"]),
    # a title is the whole title: a prefix of one open milestone and a piece of another's are unknown
    ("Loom builds", _MILESTONE_BODY, [], _OPEN, True, ["no open milestone is titled 'Loom builds'", *_OPEN]),
    ("Loom for a few", _MILESTONE_BODY, [], _OPEN, True, ["no open milestone is titled 'Loom for a few'", *_OPEN]),
], ids=["a text with problems", "a new title over the cap", "no text", "an unknown title", "no milestone is open",
        "a prefix of a title", "a piece of a title"])
def test_edit_milestone_is_refused(tmp_path, title, text, extra, open_, read, needles):
    """A refused edit PATCHes nothing; a bad text or title is refused before anything is read, and an unknown
    title after the one read, naming the open milestones."""
    args = ["edit", "milestone", title, *extra]
    if text is not None:
        (tmp_path / "theme.md").write_text(text, encoding="utf-8")
        args += ["--body-file", str(tmp_path / "theme.md")]
    r = _run(args, env=_milestones_env(tmp_path, open_))
    assert r.returncode == 1, r.stderr
    for needle in needles:
        assert needle in r.stderr
    assert not _patches(tmp_path)
    assert bool(_calls(tmp_path)) is read


@pytest.mark.parametrize("issues, title, ok, needles", [
    (_goals(2), _OPEN[0], False, ["milestone 'Loom builds Loom' still holds 2 open issue(s)", "#1 Open goal 1", "#2 Open goal 2"]),
    ("[]", _OPEN[1], True, []),
    ("[]", "No such theme", False, ["no open milestone is titled 'No such theme'", *_OPEN]),
    ("[]", "Loom builds", False, ["no open milestone is titled 'Loom builds'", *_OPEN]),  # a prefix of a title
    ("[]", "Loom for a few", False, ["no open milestone is titled 'Loom for a few'", *_OPEN]),  # a piece of a title
], ids=["a goal open", "none open", "an unknown title", "a prefix of a title", "a piece of a title"])
def test_close_milestone(tmp_path, issues, title, ok, needles):
    """A theme closes when its goals are done: refused while an issue in it is open (named as #N title), else
    PATCHed closed. The issues are asked for by the milestone's title; an unknown title is never asked about."""
    r = _run(["close", "milestone", title], env=_milestones_env(tmp_path, FAKE_GH_OPEN_ISSUES=issues))
    assert (r.returncode == 0) is ok, r.stderr
    for needle in needles:
        assert needle in r.stderr
    patches = _patches(tmp_path)
    asked = [c for c in _calls(tmp_path) if c.startswith("issue list")]
    assert asked == ([f"issue list --state open --milestone {title} --limit 100 --json number,title"] if title in _OPEN else [])
    if ok:
        (patch,) = patches
        assert patch.startswith("api --method PATCH repos/acme/widgets/milestones/2 ") and "state=closed" in patch
        assert f"milestone #2 '{title}' closed" in r.stdout
    else:
        assert not patches


@pytest.mark.parametrize("args", [["edit", "milestone", _OPEN[0], "--body-file", "{body}"], ["close", "milestone", _OPEN[0]]],
                         ids=["edit", "close"])
def test_a_refused_patch_is_surfaced(tmp_path, args):
    """GitHub's refusal of the PATCH comes back as it came, and the door says nothing was changed."""
    body = _body_file(tmp_path, _MILESTONE_BODY)
    r = _run([str(body) if a == "{body}" else a for a in args], env=_milestones_env(tmp_path, FAKE_GH_PATCH_ERR="Not Found"))
    assert r.returncode == 1 and "was not changed" in r.stderr and "Not Found" in r.stderr


@pytest.mark.parametrize("args, write", [
    (["edit", "goal", "7", "--body-file", "{body}"], "issue edit 7 --body-file {body}"),
    (["close", "goal", "7"], "issue close 7"),
], ids=["edit", "close"])
def test_goal_is_the_default_type(tmp_path, args, write):
    """`edit goal 7` and `close goal 7` are `edit 7` and `close 7`: the goal paths are as they were."""
    body = _body_file(tmp_path)
    r = _run([str(body) if a == "{body}" else a for a in args], env=_fake_gh_env(tmp_path))
    assert r.returncode == 0, r.stderr
    assert _writes(tmp_path) == [write.replace("{body}", str(body))]


# --- the goal cap: at most 4 issues open at once, repo-wide ----------------------------------------
# Read from GitHub when a goal is filed, and a pull request is not a goal. `move` and `edit --milestone` count nothing:
# a milestone holds as many goals as its theme needs.

def _goal(tmp_path: Path, **env: str) -> subprocess.CompletedProcess:
    body = tmp_path / "body.md"
    body.write_text(_HEALTHY, encoding="utf-8")
    return _run(["create", "goal", "--title", "t", "--body-file", str(body), "--milestone", _GOAL],
                env=_fake_gh_env(tmp_path, **env))


def _creates(tmp_path: Path) -> list[str]:
    return [c for c in _calls(tmp_path) if "issue create" in c]


def test_create_goal_refused_at_cap(tmp_path):
    """create goal is refused when 4 issues are open, naming them, and nothing is created."""
    r = _goal(tmp_path, FAKE_GH_OPEN_ISSUES=_goals(4))
    assert r.returncode != 0, "create goal should refuse at cap"
    assert "4 open issues (cap 4 at once)" in r.stderr
    for n in range(1, 5):
        assert f"#{n} Open goal {n}" in r.stderr, "it names what is open"
    assert len(_creates(tmp_path)) == 0, "no gh issue create should be called when the cap is reached"


@pytest.mark.parametrize("count", [1, 3])
def test_create_goal_succeeds_below_cap(tmp_path, count):
    """create goal succeeds when 1 or 3 issues are open."""
    r = _goal(tmp_path, FAKE_GH_OPEN_ISSUES=_goals(count))
    assert r.returncode == 0, r.stderr
    assert len(_creates(tmp_path)) == 1, "gh issue create should be called when below cap"


def test_pull_requests_are_not_counted(tmp_path):
    """Every issue is a goal issue and a pull request is not: 3 issues beside 5 open PRs is 3, and no PR is listed."""
    r = _goal(tmp_path, FAKE_GH_OPEN_ISSUES=_goals(3), FAKE_GH_OPEN_PRS=_open(*(f"PR {n}" for n in range(5))))
    assert r.returncode == 0, r.stderr
    assert not [c for c in _calls(tmp_path) if c.startswith("pr ")]


def test_create_cap_refused_with_stderr(tmp_path):
    """create goal refuses at cap even when gh prints a stderr notice."""
    r = _goal(tmp_path, FAKE_GH_OPEN_ISSUES=_goals(4), FAKE_GH_STDERR_NOTICE="1")
    assert r.returncode != 0, "create goal should refuse at cap even with stderr notice"
    assert "4 open issues" in r.stderr
    assert len(_creates(tmp_path)) == 0, "no gh issue create should be called when the cap is reached"


def test_create_goal_bad_count(tmp_path):
    """create goal fails closed when what gh serves is no list."""
    r = _goal(tmp_path, FAKE_GH_OPEN_ISSUES="oops")
    assert r.returncode != 0, "create goal should refuse with an unreadable list"
    assert "could not read an open-issue count" in r.stderr
    assert len(_creates(tmp_path)) == 0, "no gh issue create should be called when the count is invalid"


# --- no cap on a milestone's goals: move and edit --milestone count nothing ---------------------

@pytest.mark.parametrize("number", ["99", "3"], ids=["not open", "open"])
def test_move_has_no_cap(tmp_path, number):
    """move <n> <title> moves with 4 open already, whether <n> is one of them or not (it once refused a fifth), and reads no list."""
    env = _fake_gh_env(tmp_path, FAKE_GH_OPEN_ISSUES=_goals(4))
    r = _run(["move", number, _GOAL], env=env)
    assert r.returncode == 0, r.stderr
    assert len([c for c in _calls(tmp_path) if "issue edit" in c]) == 1
    assert not [c for c in _calls(tmp_path) if "issue list" in c]


@pytest.mark.parametrize("number", ["99", "3"], ids=["not open", "open"])
def test_edit_milestone_has_no_cap(tmp_path, number):
    """edit --milestone puts an issue into a milestone with 4 open already, <n> one of them or not, and reads no list."""
    body = tmp_path / "body.md"
    body.write_text(_HEALTHY, encoding="utf-8")
    env = _fake_gh_env(tmp_path, FAKE_GH_OPEN_ISSUES=_goals(4))
    r = _run(["edit", number, "--body-file", str(body), "--milestone", _GOAL], env=env)
    assert r.returncode == 0, r.stderr
    assert len([c for c in _calls(tmp_path) if "issue edit" in c]) == 1
    assert not [c for c in _calls(tmp_path) if "issue list" in c]


def test_edit_no_milestone_no_cap_check(tmp_path):
    """edit without --milestone does not consult the cap (no gh issue list call)."""
    body = tmp_path / "body.md"
    body.write_text(_HEALTHY, encoding="utf-8")
    env = _fake_gh_env(tmp_path, FAKE_GH_OPEN_ISSUES=_goals(4))
    r = _run(["edit", "99", "--body-file", str(body)], env=env)
    assert r.returncode == 0, r.stderr
    # Ensure no list calls were made (cap not consulted).
    lists = [c for c in _calls(tmp_path) if "issue list" in c]
    assert len(lists) == 0, "no gh issue list should be called when --milestone is not provided"
    # Ensure the edit call did reach gh.
    edits = [c for c in _calls(tmp_path) if "issue edit" in c]
    assert len(edits) == 1, "gh issue edit should be called normally when no --milestone"


# --- alternate milestone spelling refusal ---------------------------

@pytest.mark.parametrize(
    "cmd, arg_form",
    [
        (["create", "goal", "--title", "t", "--body-file", None, "-m", _GOAL], "create with -m"),
        (["create", "goal", "--title", "t", "--body-file", None, f"--milestone={_GOAL}"], "create with --milestone="),
        (["edit", "99", "--body-file", None, "-m", _GOAL], "edit with -m"),
        (["edit", "99", "--body-file", None, f"--milestone={_GOAL}"], "edit with --milestone="),
    ],
)
def test_milestone_alt_spelling_refused(tmp_path, cmd, arg_form):
    """Refuse -m and --milestone=<title> spellings; only --milestone <title> is allowed."""
    body = tmp_path / "body.md"
    body.write_text(_HEALTHY, encoding="utf-8")
    # Replace None placeholder with actual body path
    cmd = [body if c is None else c for c in cmd]
    env = _fake_gh_env(tmp_path)
    r = _run(cmd, env=env)
    assert r.returncode != 0, f"{arg_form} should be refused"
    assert "use --milestone <title>" in r.stderr
    # Ensure no create or edit call reached gh.
    creates = [c for c in _calls(tmp_path) if "issue create" in c]
    edits = [c for c in _calls(tmp_path) if "issue edit" in c]
    assert len(creates) == 0 and len(edits) == 0, "no gh call should reach after refusal"


# --- temp files go where $TMPDIR says (and the tracker door makes none) --------------------------------
# macOS's bare `mktemp` ignores $TMPDIR and writes to the per-user temp dir, which Claude Code's OS
# sandbox refuses: the doors and the guard failed in a sandboxed session until each call named its
# template under ${TMPDIR:-/tmp}, as the guard does. macOS randomizes only a template's trailing X's, so
# it ends in them: a suffix would be the literal name, and two runs would collide. The scan reads every
# tracked file of scripts/ and .githooks/ and is tested against known-bad lines; a recording mktemp ahead
# of the real one on PATH proves what each remaining call site asks for (the guard's), and that the
# tracker door asks for none.

# A `mktemp` word, path-qualified or not, and its arguments: to the end of the command (a closing paren, a
# backtick, `;` `|` `&`) or the next mktemp, so every call of a line is read.
_MKTEMP_CALL = re.compile(r"(?<![\w.-])(?:[\w.~/-]*/)?mktemp(?![\w.-])(?P<args>(?:(?!mktemp)[^)\n;|&`])*)")
# What a call may pass: `-d`, then one quoted template, then redirects. The directory is ${TMPDIR:-/tmp}, or
# the shell pr-land.sh's `${tmp:-${TMPDIR:-/tmp}}`; the name has no path and ends in six X's (no suffix, no `-t`, no `-p`).
_TMPDIR = r"(?:\$\{TMPDIR:-/tmp\}|\$\{tmp:-\$\{TMPDIR:-/tmp\}\})"
_ARGS = re.compile(rf'\s*(?:-d\s+)?"{_TMPDIR}/[^"/]*XXXXXX"(?:\s+\d*>>?\S+)*\s*(?:#.*)?')


def _code_lines(text: str):
    return [(no, line) for no, line in enumerate(text.splitlines(), 1) if not line.lstrip().startswith("#")]


def _mktemp_calls(text: str) -> list[tuple[int, str, bool]]:
    """Every `mktemp` call of a shell text as (line number, line, templated as above). A comment line has none."""
    return [(no, line.strip(), bool(_ARGS.fullmatch(call["args"])))
            for no, line in _code_lines(text) for call in _MKTEMP_CALL.finditer(line)]


def _mktemp_words(text: str) -> int:
    """How often the word occurs outside comments, whatever surrounds it: each must be a call the scan read."""
    return sum(line.count("mktemp") for _, line in _code_lines(text))


def _refused(text: str) -> bool:
    calls = _mktemp_calls(text)
    return not all(ok for *_, ok in calls) or len(calls) != _mktemp_words(text)


_GOOD_MKTEMPS = [
    'f="$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX")"',
    'd="$(mktemp -d "${TMPDIR:-/tmp}/x.XXXXXX")" || die "no"',
    'f="$(mktemp "${tmp:-${TMPDIR:-/tmp}}/x.XXXXXX")"',  # the wrapped form the shell pr-land.sh had
    'f="$(mktemp "${TMPDIR:-/tmp}/XXXXXXXX")"',  # more than six
    'f=`mktemp "${TMPDIR:-/tmp}/x.XXXXXX"`',
    'f="$(/usr/bin/mktemp "${TMPDIR:-/tmp}/x.XXXXXX")"',
    'a=`mktemp "${TMPDIR:-/tmp}/a.XXXXXX"` b=`mktemp "${TMPDIR:-/tmp}/b.XXXXXX"`',
    'mktemp "${TMPDIR:-/tmp}/x.XXXXXX" 2>/dev/null',
    "# f=$(mktemp)  -- a comment is no call",
]
_BAD_MKTEMPS = [
    ('f="$(mktemp)"', "bare"),
    ('f="$(mktemp -d)"', "bare, -d"),
    ('f="$(mktemp 2>/dev/null)"', "bare, redirected"),
    ('f="$(/usr/bin/mktemp)"', "bare, by absolute path"),
    ('f="$(./mktemp -d)"', "bare, by relative path"),
    ('a=`mktemp "${TMPDIR:-/tmp}/a.XXXXXX"` b=`mktemp`', "a bare call after a good one, in backticks"),
    ('f="$(mktemp -d)" && g="$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX")"', "the second call does not excuse the first"),
    ('f="$(mktemp -t x)"', "-t prefix, no template"),
    ('f="$(mktemp -t "${TMPDIR:-/tmp}/x.XXXXXX")"', "-t with a template-shaped argument"),
    ('f="$(mktemp -p "${TMPDIR:-/tmp}" "x.XXXXXX")"', "-p dir"),
    ('f="$(mktemp -p /tmp "${TMPDIR:-/tmp}/x.XXXXXX")"', "-p with a template-shaped argument"),
    ('f="$(mktemp /tmp/x.XXXXXX)"', "template outside TMPDIR"),
    ('f="$(mktemp "/tmp/x.XXXXXX")"', "quoted template outside TMPDIR"),
    ('f="$(mktemp "$TMPDIR/x.XXXXXX")"', "unset TMPDIR gives /x.XXXXXX"),
    ('f="$(mktemp "${TMPDIR}/x.XXXXXX")"', "no /tmp fallback"),
    ('f="$(mktemp "${TMPDIR:-/var/tmp}/x.XXXXXX")"', "another fallback"),
    ('f="$(mktemp "${other:-${TMPDIR:-/tmp}}/x.XXXXXX")"', "the wrapped form takes the variable `tmp` alone"),
    ('f="$(mktemp "${TMPDIR:-/tmp}x.XXXXXX")"', "no directory separator"),
    ('f="$(mktemp "${TMPDIR:-/tmp}/x")"', "no random part"),
    ('f="$(mktemp "${TMPDIR:-/tmp}/x.XXXXX")"', "five X's"),
    ('f="$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX.txt")"', "a suffix: macOS makes the literal name"),
    ('f="$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX/y")"', "a path after the X's"),
    ('f="$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX" -d)"', "an option after the template"),
    ('f="$(mktemp ${TMPDIR:-/tmp}/x.XXXXXX)"', "unquoted"),
    ('d = tmp_path_factory.mktemp("x")', "a mention that is no shell call"),
]


@pytest.mark.parametrize("line", _GOOD_MKTEMPS)
def test_a_templated_mktemp_passes_the_scan(line):
    assert not _refused(line)


@pytest.mark.parametrize("line, why", _BAD_MKTEMPS, ids=[w for _, w in _BAD_MKTEMPS])
def test_a_bare_mktemp_fails_the_scan(line, why):
    assert _refused(line), why


def test_the_scan_sees_each_call_of_a_script():
    script = ('a="$(mktemp -d)"\n# mktemp\nb="$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX")"\n'
              'c=`mktemp "${TMPDIR:-/tmp}/c.XXXXXX"` d=`/usr/bin/mktemp`\n')
    seen = _mktemp_calls(script)
    assert [(no, ok) for no, _, ok in seen] == [(1, False), (3, True), (4, True), (4, False)]
    assert len(seen) == _mktemp_words(script)


def test_no_script_has_a_bare_mktemp():
    # tracked or new and not yet added (a script is read before its commit), and present on disk
    listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "scripts", ".githooks"],
                            cwd=_REPO_ROOT, capture_output=True, check=True).stdout
    paths = sorted({p for p in listed.decode().split("\0") if p and (_REPO_ROOT / p).is_file()})
    assert "scripts/tracker.sh" in paths and ".githooks/commit-msg" in paths, "the listing reads the wrong tree"
    texts = {p: (_REPO_ROOT / p).read_text(encoding="utf-8") for p in paths}
    calls = {p: _mktemp_calls(t) for p, t in texts.items()}
    # no script makes a temp file now (the doors and the guard are Python); a control keeps the scan from passing vacuously
    assert len(_mktemp_calls('f="$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX")"\n')) == 1, "the scan no longer reads a mktemp call"
    unread = [f"{p}: {_mktemp_words(t)} mktemp words, {len(calls[p])} calls read" for p, t in texts.items()
              if _mktemp_words(t) != len(calls[p])]
    assert unread == [], "a mktemp the scan does not read as a call"
    untemplated = [f"{p}:{no}: {line}" for p, found in calls.items() for no, line, ok in found if not ok]
    assert untemplated == [], ("name each template \"${TMPDIR:-/tmp}/<name>.XXXXXX\" (and -d alike), as the guard "
                               "does: the OS sandbox refuses macOS's bare mktemp")


# A recording mktemp ahead of the real one: one tab-separated line of its arguments a call, and the file (or, with
# -d, the directory) made under $SHIM_MADE itself, so a TMPDIR unset, empty or oddly spelled writes nothing real.
_MKTEMP_SHIM = """#!/bin/bash
{ printf 'mktemp'; printf '\\t%s' "$@"; printf '\\n'; } >> "${SHIM_LOG:?}"
made="${SHIM_MADE:?}/$(wc -l < "$SHIM_LOG" | tr -d ' ')"
for a in "$@"; do
    [ "$a" = -d ] && { mkdir "$made"; echo "$made"; exit 0; }
done
: > "$made"
echo "$made"
"""
_KINDS = ["plain", "space", "slash", "unset", "empty"]


def _tmpdir_of(kind: str, tmp_path: Path) -> tuple[str | None, str]:
    """(TMPDIR for the kind, None for unset; the directory, without a trailing slash, every template must name).
    The kind `missing` names a directory that is not there."""
    if kind == "missing":
        return str(tmp_path / "no-such-dir"), str(tmp_path / "no-such-dir")
    home = tmp_path / ("a b" if kind == "space" else "tmpdir")
    home.mkdir()
    if kind in ("unset", "empty"):  # ${TMPDIR:-/tmp} reads an empty TMPDIR as unset
        return (None if kind == "unset" else ""), "/tmp"
    return (f"{home}/" if kind == "slash" else str(home)), str(home)


def _recording_mktemp(tmp_path: Path) -> dict:
    """The environment of a recording mktemp: the shim in tmp_path/bin and the paths it writes."""
    (tmp_path / "bin").mkdir(exist_ok=True)
    shim = tmp_path / "bin" / "mktemp"
    shim.write_text(_MKTEMP_SHIM, encoding="utf-8")
    shim.chmod(0o755)
    made = tmp_path / "made"
    made.mkdir()
    return {"SHIM_LOG": str(tmp_path / "mktemp.log"), "SHIM_MADE": str(made)}


# The door once made a temp file at each of three sites (gh's stderr, read apart from its answer); the process call
# reads the two streams apart without one, so it makes none, and a TMPDIR it never looks at cannot break it.
_SITES = {
    "thread": ["edit", "7", "--body-file", "{body}"],
    "goal-cap": ["create", "goal", "--title", "t", "--body-file", "{body}", "--milestone", "A theme"],
    "milestone-cap": ["create", "milestone", "--title", "t", "--body-file", "{body}"],
}


def _site(tmp_path: Path, site: str) -> list[str]:
    body = _body_file(tmp_path, _MILESTONE_BODY if site == "milestone-cap" else _HEALTHY)
    return [str(body) if c == "{body}" else c for c in _SITES[site]]


@pytest.mark.parametrize("site", _SITES)
def test_the_door_makes_no_temp_file(tmp_path, monkeypatch, site):
    """Nothing of the tempfile module is reached, so no TMPDIR can matter to the door in the OS sandbox."""
    def made(*args, **kwargs):
        raise AssertionError("the door made a temp file")
    for name in ("mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile", "TemporaryDirectory", "SpooledTemporaryFile"):
        monkeypatch.setattr(tempfile, name, made)
    r = _run(_site(tmp_path, site), env=_fake_gh_env(tmp_path))
    assert r.returncode == 0, r.stderr


_TMPDIR_RUNS = [("thread", kind) for kind in [*_KINDS, "missing"]] + [("goal-cap", "missing"), ("milestone-cap", "missing")]


@process
@pytest.mark.parametrize(("site", "kind"), _TMPDIR_RUNS, ids=[f"{site}-{kind}" for site, kind in _TMPDIR_RUNS])
def test_a_tmpdir_is_not_needed(tmp_path, site, kind):
    """Through the wrapper, with a recording mktemp ahead of the real one: whatever TMPDIR is (a directory with a
    space or a trailing slash, empty, unset, or not there), the command succeeds and no mktemp is asked for."""
    tmpdir, _ = _tmpdir_of(kind, tmp_path)
    env = _fake_gh_env(tmp_path, TMPDIR=tmpdir, **_recording_mktemp(tmp_path))
    r = _wrapper(_site(tmp_path, site), env=env)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "mktemp.log").exists(), "the wrapper or the door asked for a temp file"
    assert list((tmp_path / "made").iterdir()) == []
    assert kind != "missing" or not Path(tmpdir).exists(), "the door made the directory TMPDIR names"


@process
@pytest.mark.parametrize("kind", _KINDS)
def test_the_guard_makes_no_temp_file(tmp_path, kind):
    """The guard catches the delete reader's stderr in process, so whatever TMPDIR is, it asks for no temp file."""
    tmpdir, _ = _tmpdir_of(kind, tmp_path)
    env = {**os.environ, **_recording_mktemp(tmp_path), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    env = {k: v for k, v in {**env, "TMPDIR": tmpdir}.items() if v is not None}
    payload = {"tool_input": {"command": "ls"}, "cwd": str(tmp_path), "agent_id": "a-worker"}
    done = subprocess.run(["bash", str(_REPO_ROOT / "scripts" / "tracker-guard.sh")], input=json.dumps(payload),
                          capture_output=True, text=True, env=env)
    assert done.returncode == 0 and done.stdout == "", done.stderr + done.stdout
    assert not (tmp_path / "mktemp.log").exists(), "the guard asked for a temp file"
    assert list((tmp_path / "made").iterdir()) == []


# --- the wrapper: only what the process boundary proves -------------------------------------------------------
# tracker.sh holds the path and the interpreter; the decisions are tracker.py's, tested in process above. These cases
# run the wrapper itself, with the stub gh, and assert what only a process shows: that it reaches the door, passes the
# arguments whole and the status through, and that the gh calls happen, in this order.

def test_the_wrapper_is_thin():
    text = _TRACKER_SH.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert len(text.splitlines()) < 40
    assert 'exec uv run --offline --no-project --python \'>=3.11\' python "$HERE/tracker.py" "$@"' in code
    for decision in ("awk", "jq", "sed", "grep", "wc", "mktemp", "MAX_", "WHY_MIN", "die()", "usage()"):
        assert decision not in code, f"the wrapper decides: {decision}"
    assert (_TRACKER_SH.parent / "tracker.py").is_file()


_REPO_VIEW = "repo view --json nameWithOwner -q .nameWithOwner"
_ISSUES = "issue list --state open --limit 100 --json number,title"
_MILESTONES = "api repos/acme/widgets/milestones?state=open&per_page=100"
_GRAPHQL = "api graphql -f query=query($owner: String!, $name: String!, $number: Int!) {"
_ASK = f"issue list --state open --milestone {_OPEN[1]} --limit 100 --json number,title"
_STALE = ("issue list --state open --limit 200 --json number,title,updatedAt,labels -q .[] | "
          "select((now - (.updatedAt | fromdateiso8601)) > (14 * 86400))")
# A command, the gh calls it makes in order ({body} is the file it is given, {new} the body of an edit), and a line
# of what it says. `edit` reads the thread first: the repo, then the one GraphQL query.
_FLOWS = {
    "create goal": (["create", "goal", "--title", "t", "--body-file", "{body}", "--milestone", _GOAL],
                    [_ISSUES, "issue create --title t --body-file {body} --milestone " + _GOAL], "issues/99"),
    "create goal outside": (["create", "goal", "--title", "t", "--no-milestone", "--body-file", "{body}"],
                            [_ISSUES, "issue create --title t --body-file {body}"], "issues/99"),
    "edit goal": (["edit", "7", "--body-file", "{new}", "--title", "u"],
                  [_REPO_VIEW, _GRAPHQL, "issue edit 7 --body-file {new} --title u"], ""),
    "tick a box": (["edit", "goal", "7", "--body-file", "{tick}"], [_REPO_VIEW, _GRAPHQL, "issue edit 7 --body-file {tick}"],
                   "only task-list boxes change"),
    "count edits": (["edits", "7", "--count"], [_REPO_VIEW, _GRAPHQL], "0"),
    "list edits": (["edits", "7"], [_REPO_VIEW, _GRAPHQL], "#7 (Issue): body 0 edits, 0 count against the cap of 3"),
    "close goal": (["close", "7"], ["issue close 7"], "tracker: closed #7."),
    "move": (["move", "12", "A theme with spaces"], ["issue edit 12 --milestone A theme with spaces"],
             "#12 moved into milestone 'A theme with spaces'"),
    "stale": (["stale"], [_STALE], "open issues untouched for >14d (surfaced, never auto-closed):"),
    "create milestone": (["create", "milestone", "--title", _GOAL, "--body-file", "{body}"],
                         [_REPO_VIEW, _MILESTONES, "api --method POST repos/acme/widgets/milestones -f title=" + _GOAL +
                          " -F description=@{body} -q .number"], f"milestone #5 '{_GOAL}' created"),
    "edit milestone": (["edit", "milestone", _OPEN[1], "--body-file", "{body}", "--title", "New"],
                       [_REPO_VIEW, _MILESTONES, "api --method PATCH repos/acme/widgets/milestones/2 "
                        "-F description=@{body} -f title=New -q .number"], "milestone #2 'New' edited"),
    "close milestone": (["close", "milestone", _OPEN[1]],
                        [_REPO_VIEW, _MILESTONES, _ASK, "api --method PATCH repos/acme/widgets/milestones/2 -f state=closed "
                         "-q .number"], f"milestone #2 '{_OPEN[1]}' closed"),
}


def _flow(tmp_path: Path, name: str):
    """(arguments, environment, the gh calls) of one flow, with the files it names written under tmp_path."""
    args, calls, said = _FLOWS[name]
    body = _body_file(tmp_path, _MILESTONE_BODY if "milestone" in name else _HEALTHY)
    new = tmp_path / "new.md"
    new.write_text(_BOX.replace("A history.", "A longer history."), encoding="utf-8")
    tick = tmp_path / "tick.md"
    tick.write_text(_BOX.replace("- [ ] one", "- [x] one"), encoding="utf-8")
    open_ = _OPEN[:1] if name == "create milestone" else _OPEN  # a second theme still fits under the cap
    env = _fake_gh_env(tmp_path, FAKE_GH_THREAD=_thread_file(tmp_path, body=_BOX), FAKE_GH_OPEN_MILESTONES=_open(*open_),
                       FAKE_GH_OPEN_ISSUES="[]", FAKE_GH_MILESTONE_NUM="5")
    fill = {"{body}": str(body), "{new}": str(new), "{tick}": str(tick)}

    def put(text: str) -> str:
        for key, value in fill.items():
            text = text.replace(key, value)
        return text
    return [put(a) for a in args], env, [put(c) for c in calls], said


@pytest.mark.parametrize("name", _FLOWS)
def test_the_gh_calls_come_in_order(tmp_path, name):
    args, env, calls, said = _flow(tmp_path, name)
    r = _run(args, env=env)
    assert r.returncode == 0, r.stderr
    assert _calls(tmp_path) == calls
    assert said in r.stdout


@process
@pytest.mark.parametrize("name", ["create goal", "edit goal", "tick a box", "count edits", "close goal", "move",
                                  "create milestone", "edit milestone", "close milestone"])
def test_the_wrapper_forwards_gh_calls(tmp_path, name):
    """The same flows through bash and uv: the arguments reach the door whole (a title with spaces), the stub gh is
    the one on PATH, and the status and both streams come back."""
    args, env, calls, said = _flow(tmp_path, name)
    r = _wrapper(args, env=env)
    assert r.returncode == 0, r.stderr
    assert _calls(tmp_path) == calls
    assert said in r.stdout


@process
@pytest.mark.parametrize("args, code, stream, needle", [
    (["lint", "goal", "{body}"], 0, "stdout", "passes the contract"),
    (["lint", "goal", "{short}"], 1, "stderr", "missing required section(s): '## Why'"),
    (["lint", "goal", "{nowhere}"], 1, "stderr", "no such file: "),
    (["lint", "body.md"], 2, "stderr", "lint takes a type: goal or milestone"),
    (["bogus"], 2, "stderr", "usage:"),
    ([], 2, "stderr", "tracker.sh edits  <number> [--count]"),
    (["move", "12", ""], 1, "stderr", "move: the milestone title must be non-empty."),
], ids=["a body passes", "a section missing", "no such file", "no type", "an unknown verb", "no arguments", "an empty argument"])
def test_the_wrapper_runs_the_door(tmp_path, args, code, stream, needle):
    """The status is the door's (0 done, 1 refused, 2 usage) and each line comes on its own stream; an empty argument
    arrives empty."""
    (tmp_path / "short.md").write_text(_drop(_HEALTHY, "Why"), encoding="utf-8")
    fill = {"{body}": _body_file(tmp_path), "{short}": tmp_path / "short.md", "{nowhere}": tmp_path / "gone.md"}
    r = _wrapper([str(fill.get(a, a)) for a in args], env=_fake_gh_env(tmp_path))
    assert r.returncode == code, r.stderr
    assert needle in getattr(r, stream)
    assert not _calls(tmp_path)


@process
def test_the_wrapper_follows_GH(tmp_path):
    """The PR doors set GH to their stub and call the wrapper for edit counts: it must follow."""
    env = _fake_gh_env(tmp_path)
    other = tmp_path / "stub-named-otherwise"
    other.write_text((tmp_path / "bin" / "gh").read_text(), encoding="utf-8")
    other.chmod(0o755)
    r = _wrapper(["edits", "7", "--count"], env={"FAKE_GH_LOG": env["FAKE_GH_LOG"], "GH": str(other)})
    assert r.returncode == 0 and r.stdout.strip() == "0", r.stderr
    assert any(c.startswith("api graphql") for c in _calls(tmp_path))


@process
@pytest.mark.parametrize("locale", ["C", "en_US.UTF-8"])
def test_a_locale_changes_no_count(tmp_path, locale):
    """2000 words joined by NO-BREAK SPACEs are one word in the wrapper's process whatever the locale."""
    f = _body_file(tmp_path, _MINIMAL + " ".join(["w"] * 2000))
    r = _wrapper(["lint", "goal", str(f)], env={"LC_ALL": locale})
    assert r.returncode == 0, (locale, r.stderr)
    assert f"{_MINIMAL_WORDS + 1}/400 words" in r.stdout


# --- a gh that fails halfway: every read fails closed, and gh's message is the refusal's --------------------

@pytest.mark.parametrize("args, fail, said, started", [
    (["create", "goal", "--title", "t", "--body-file", "{body}", "--milestone", _GOAL], "issue list",
     "could not read the open issues: gh: HTTP 502", "issue create"),
    (["create", "milestone", "--title", "t", "--body-file", "{milestone}"], "api repos/acme/widgets/milestones?state=open",
     "could not read the open milestones: gh: HTTP 502", "api --method POST"),
    (["create", "milestone", "--title", "t", "--body-file", "{milestone}"], "repo view",
     "gh: HTTP 502\ntracker: could not resolve the current repo (gh repo view failed).", "api --method POST"),
    (["edit", "milestone", _OPEN[0], "--body-file", "{milestone}"], "api repos/acme/widgets/milestones?state=open",
     "could not read the open milestones: gh: HTTP 502", "api --method PATCH"),
    (["close", "milestone", _OPEN[0]], "issue list", f"could not read the open issues of milestone '{_OPEN[0]}': gh: HTTP 502",
     "api --method PATCH"),
    (["close", "milestone", _OPEN[0]], "repo view", "gh: HTTP 502\ntracker: could not resolve the current repo", "issue list"),
    (["edit", "7", "--body-file", "{new}"], "api graphql", "could not read #7's edit history: gh: HTTP 502", "issue edit"),
    (["edit", "7", "--body-file", "{new}"], "repo view",
     "could not read #7's edit history: gh: HTTP 502\ntracker: could not resolve the current repo (gh repo view failed).",
     "api graphql"),
    (["edits", "7", "--count"], "api graphql", "could not read #7's edit history: gh: HTTP 502", ""),
    (["edits", "7"], "repo view", "could not read #7's edit history: gh: HTTP 502\ntracker: could not resolve", "api graphql"),
], ids=["goal cap", "milestone cap", "milestone cap, no repo", "edit milestone", "close milestone", "close milestone, no repo",
        "edit", "edit, no repo", "edits", "edits, no repo"])
def test_a_failed_read_fails_closed(tmp_path, args, fail, said, started):
    """Nothing is written after a read gh could not answer, the refusal carries gh's own message, and a repo view
    that fails mid-way says so after gh's words (the thread read keeps both in one message)."""
    (tmp_path / "milestone.md").write_text(_MILESTONE_BODY, encoding="utf-8")
    (tmp_path / "new.md").write_text(_BOX.replace("A history.", "A longer history."), encoding="utf-8")
    fill = {"{body}": _body_file(tmp_path), "{milestone}": tmp_path / "milestone.md", "{new}": tmp_path / "new.md"}
    env = _milestones_env(tmp_path, FAKE_GH_FAIL=fail, FAKE_GH_THREAD=_thread_file(tmp_path, body=_BOX),
                          FAKE_GH_OPEN_ISSUES="[]")
    r = _run([str(fill.get(a, a)) for a in args], env=env)
    assert r.returncode == 1 and r.stdout == "", r.stdout
    assert said in r.stderr, r.stderr
    assert not started or not [c for c in _calls(tmp_path) if c.startswith(started)]
    assert _calls(tmp_path), "gh was asked, and the failure was its answer"


@pytest.mark.parametrize("args, fail, said", [
    (["close", "7"], "issue close", "tracker: closed"),
    (["close", "goal", "7"], "issue close", "tracker: closed"),
    (["move", "12", _GOAL], "issue edit", "moved into milestone"),
], ids=["close", "close goal", "move"])
def test_a_failed_write_says_nothing_done(tmp_path, args, fail, said):
    """gh's status and message pass through as they came and the door claims nothing it did not do."""
    r = _run(args, env=_fake_gh_env(tmp_path, FAKE_GH_FAIL=fail, FAKE_GH_FAIL_MSG="gh: Resource not accessible"))
    assert r.returncode == 1 and "gh: Resource not accessible" in r.stderr
    assert said not in r.stdout


def test_a_listing_that_fails_is_not_fatal(tmp_path):
    """`stale` only surfaces: gh failing leaves its message and a zero status, never a refusal."""
    r = _run(["stale", "30"], env=_fake_gh_env(tmp_path, FAKE_GH_FAIL="issue list"))
    assert r.returncode == 0 and "gh: HTTP 502" in r.stderr
    assert r.stdout == "open issues untouched for >30d (surfaced, never auto-closed):\n"
    assert _calls(tmp_path) == [_STALE.replace("14 * 86400", "30 * 86400")]


def test_a_blank_day_count_is_14(tmp_path):
    assert _run(["stale", ""], env=_fake_gh_env(tmp_path)).stdout.startswith("open issues untouched for >14d")


def test_a_missing_gh_fails_closed(tmp_path):
    r = _run(["create", "goal", "--title", "t", "--body-file", str(_body_file(tmp_path)), "--milestone", _GOAL],
             env={"GH": str(tmp_path / "no-such-gh")})
    assert r.returncode == 1 and "command not found" in r.stderr and "no-such-gh" in r.stderr
    assert r.stdout == ""


def test_an_empty_GH_is_the_default(tmp_path):
    r = _run(["edits", "7", "--count"], env=_fake_gh_env(tmp_path, GH=""))
    assert r.returncode == 0 and r.stdout == "0\n", r.stderr


# --- the matches that once read as none (printf | grep) ---------------------------------------------------------
# Three lines of the bash door piped printf into grep: the headings (`grep -qxE`, which leaves at its first match) and
# the references of Done and of Open (`grep -oE`). Under pipefail a grep that left before printf had written everything
# killed printf with SIGPIPE, and the pipeline read the match as none: the old door reported all six required sections
# missing on a valid 390-word body whose 150 headings fill 900 KB. In Python there is no pipe; these pin what the
# lines were meant to do.

_HUGE = "".join(f"## {'x' * 6000}{n}\n" for n in range(150))


def test_a_huge_body_loses_no_section(tmp_path):
    body = _HEALTHY + "\n" + _HUGE
    assert len(tracker.WORD.findall(body)) <= 400 and len(body) > 900_000
    r = _lint(tmp_path, body)
    assert r.returncode == 0, r.stderr[:300]
    assert [name for name, _ in tracker.headings(body)][:6] == [name for name, _ in tracker.headings(_HEALTHY)]


def test_a_huge_body_still_misses_a_section(tmp_path):
    """The converse: only the section that is not there is named, whatever lies around it."""
    r = _lint(tmp_path, _drop(_HEALTHY, "Never") + "\n" + _HUGE)
    assert r.returncode == 1 and "missing required section(s): '## Never'\n" in r.stderr, r.stderr[:300]


def test_a_huge_section_keeps_its_refs(tmp_path):
    body = _HEALTHY.replace("Exits zero.", "x" * 1_000_000 + " after #7")
    r = _lint(tmp_path, body)
    assert r.returncode == 1 and "## Done references another issue: #7\n" in r.stderr
    waiting = _lint(tmp_path, _HEALTHY + "\n## Open\n" + "y" * 1_000_000 + " needs #9\n")
    assert waiting.returncode == 0 and "## Open references another issue: #9\n" in waiting.stderr


def test_references_are_sorted_and_unique(tmp_path):
    """What `sort -u | tr` printed: each reference once, in text order of the strings (`#100` before `#12`)."""
    done = _lint(tmp_path, _HEALTHY.replace("Exits zero.", "Needs #3 and #12, then #3 and #100 and #12."))
    assert "## Done references another issue: #100 #12 #3\n" in done.stderr
    assert "checking #100 #12 #3, it is not" in done.stderr
    waiting = _lint(tmp_path, _HEALTHY + "\n## Open\nSee #3, #12, #3.\n")
    assert "## Open references another issue: #12 #3\n" in waiting.stderr
    assert "If #12 #3 settles it" in waiting.stderr


def test_the_matchers_are_pure_functions():
    """No pipe, no process, no state between calls: the same text gives the same answer however often it is read."""
    for _ in range(2):
        assert [name for name, _ in tracker.headings(_HEALTHY)] == [
            "why", "rules that must hold", "checklist", "tricky cases to test", "never", "done"]
        assert tracker.section(_HEALTHY, ("done",)) == ["Exits zero."]
        assert tracker.check_independence(_HEALTHY.replace("Exits zero.", "x")) == []


# --- the tricky cases, as functions ------------------------------------------------------------------------

def test_a_fenced_why_is_no_why(tmp_path):
    """A `## Why` shown in a code example is text: it is not the section, supplies no history to the thin-Why
    smell and ends no section (the body below keeps its Done)."""
    shown = "```\n## Why\n" + _LONG_WHY + "\n```\n"
    r = _lint(tmp_path, _drop(_HEALTHY, "Why") + shown)
    assert r.returncode == 1 and "missing required section(s): '## Why'" in r.stderr
    thin = _lint(tmp_path, _MINIMAL.replace("## Done\n", "## Done\n" + shown))
    assert thin.returncode == 0 and "## Why is 8 chars" in thin.stderr
    assert tracker.section(_MINIMAL.replace("## Done\n", "## Done\n" + shown), ("why",), True) == ["Because.", ""]
    assert tracker.section(_MINIMAL.replace("## Done\n", "## Done\n" + shown), ("done",), True)[:5] == [
        "```", "## Why", _LONG_WHY, "```", "The command exits zero."]


def test_crlf_fences_and_proofs_are_read(tmp_path):
    """The CR at the end of a fence line is no text after the mark: the fence closes, and the heading after it counts;
    a wrapped task line keeps its proof, and a CRLF milestone keeps its markers."""
    body = (_drop(_HEALTHY, "Never") + "```\ncode\n```\n## Never\n- a thing.\n").replace("\n", "\r\n")
    assert _lint(tmp_path, body).returncode == 0
    wrapped = _HEALTHY.replace(" (each line's proof: a test that fails without it)", "")
    wrapped = wrapped.replace("- [ ] one", "- [ ] one,\n  wrapped, proof: test_one").replace("\n", "\r\n")
    assert _lint(tmp_path, wrapped).returncode == 0
    assert _lint(tmp_path, _MILESTONE_BODY.replace("\n", "\r\n"), "milestone").returncode == 0


@pytest.mark.parametrize("dress", ["plain", "crlf", "no final newline", "fenced", "markdown tokens"])
def test_400_words_in_any_dress(tmp_path, dress):
    """Exactly 400 words pass and 401 refuse whatever they are made of: markdown tokens (`-`, `[`, `]`) and a fence's
    marks are words, the line ending and the final newline change nothing."""
    def build(words: int) -> str:
        need = words - _MINIMAL_WORDS
        if dress == "fenced":  # the two fence marks are words themselves
            text = _MINIMAL + "```\n" + "word " * (need - 2) + "\n```\n"
        elif dress == "markdown tokens":  # `- [ ] ` is three words
            text = _MINIMAL + "- [ ] " * (need // 3) + "x " * (need % 3)
        else:
            text = _MINIMAL + "word " * need
        return text.replace("\n", "\r\n") if dress == "crlf" else text.rstrip("\n") if dress == "no final newline" else text
    ok, over = build(400), build(401)
    assert (len(tracker.WORD.findall(ok)), len(tracker.WORD.findall(over))) == (400, 401)
    passed = _lint(tmp_path, ok)
    assert passed.returncode == 0 and "400/400 words" in passed.stdout, passed.stderr
    refused = _lint(tmp_path, over)
    assert refused.returncode == 1 and "body is 401 words, cap is 400" in refused.stderr


@pytest.mark.parametrize(("old", "new", "only"), [
    ("- [ ] a", "- [x] a", True), ("- [x] a", "- [X] a", True), ("- [x] a", "- [ ] a", True),
    ("* [ ] a\n  + [x] b", "* [x] a\n  + [ ] b", True), ("- [ ] a\n\n", "- [x] a", True), ("- [ ] a\r\n", "- [x] a\n", True),
    ("- [ ] a", "- [ ] a", False), ("- [ ] a", "- [x] a, b", False), ("- [ ] a", "- [x]  a", False),
    ("1. [ ] a", "1. [x] a", False), ("a [ ] b", "a [x] b", False), ("- [ ] a", "- [x] a\n- [ ] b", False),
    ("- [ ] a", "", False), ("", "", False),
], ids=["tick", "capital X", "untick", "nested stars", "trailing blank", "crlf", "same", "tick and a word", "tick and a space",
        "numbered", "mid-line", "a line added", "all removed", "both empty"])
def test_tick_only_reads_the_boxes(old, new, only):
    """A box-only edit is exempt from the cap; an edit that also changes text, a list marker's kind or a line is not."""
    assert tracker.tick_only(old, new) is only
    assert tracker.tick_only(new, old) is only


def test_a_tick_beside_text_counts(tmp_path):
    """With the cap spent: ticking alone goes through, ticking and rewording a line is refused."""
    ticked = _BOX.replace("- [ ] one", "- [x] one")
    assert _edit(tmp_path, ticked, edits=_TEXT_HISTORY)[0].returncode == 0
    (tmp_path / "t").mkdir()
    r, _ = _edit(tmp_path / "t", ticked.replace("A history.", "A story."), edits=_TEXT_HISTORY)
    assert r.returncode == 1 and "already took 3 edits" in r.stderr


def test_the_original_is_the_last_revision():
    """`counted_body_edits` on threads built by hand: the original revision is no edit, a tick is exempt, a revision
    hidden beyond the page counts but for the original."""
    ticked = _BOX.replace("- [ ] one", "- [x] one")
    def thread(revisions, total=None):
        return tracker.Thread("Issue", _BOX, len(revisions) if total is None else total, list(revisions))
    assert tracker.counted_body_edits(thread([])) == 0
    assert tracker.counted_body_edits(thread([_BOX + "b", _BOX + "a"])) == 1  # the oldest listed is the original
    assert tracker.counted_body_edits(thread([ticked, _BOX])) == 0
    assert tracker.counted_body_edits(thread([_BOX, ticked], total=5)) == 3
    assert [tracker.real_edits(n) for n in (0, 1, 2, 5)] == [0, 0, 1, 4]


def test_a_milestone_needs_its_whole_title():
    listed = json.dumps([{"number": 4, "title": "Loom builds Loom"}, {"number": 9, "title": "Loom builds Loom"},
                         {"number": None, "title": "Nameless"}])
    assert tracker.milestone_number(listed, "Loom builds Loom") == "4"
    for title in ("Loom builds", "builds Loom", "loom builds loom", "Loom builds Loom ", "Nameless", ""):
        with pytest.raises(tracker.Refusal, match=f"no open milestone is titled '{re.escape(title)}'. open now:\n  - Loom builds Loom"):
            tracker.milestone_number(listed, title)
    with pytest.raises(tracker.Refusal, match=r"\(none\)"):
        tracker.milestone_number("[]", "x")
    for unreadable in ("", "oops", "{}", "null", "[1, 2]", '"a"'):
        with pytest.raises(tracker.Refusal, match="could not read an open-milestone count"):
            tracker.milestone_number(unreadable, "x")


def test_a_list_that_is_no_list_fails_closed():
    for noun, served in (("issue", "oops"), ("issue", "[1,2]"), ("issue", "{}"), ("milestone", "")):
        with pytest.raises(tracker.Refusal, match=f"could not read an open-{noun} count"):
            tracker.refuse_at_cap(noun, 4, served, tracker.issue_line, "why")
    tracker.refuse_at_cap("issue", 4, "[]", tracker.issue_line, "why")
    with pytest.raises(tracker.Refusal) as stop:
        tracker.refuse_at_cap("issue", 1, '[{"number": 3, "title": "A"}]', tracker.issue_line, "close one")
    assert str(stop.value) == "1 open issues (cap 1 at once): close one\n  open now:\n  - #3 A"


@pytest.mark.parametrize("answer", ['{"data": {"repository": {"issueOrPullRequest": null}}}', "{}", "[]", "null", "oops", ""])
def test_an_unreadable_thread_is_no_thread(tmp_path, answer):
    """Anything but an issue or PR with its history is refused, whatever it is, and nothing is written."""
    (tmp_path / "t.json").write_text(answer, encoding="utf-8")
    r = _edit_or_edits(tmp_path, "edit", FAKE_GH_THREAD=str(tmp_path / "t.json"))
    assert r.returncode == 1 and "is not an issue or PR in this repo, or its history could not be read" in r.stderr
    assert _writes(tmp_path) == []


# --- a deviation, fixed: awk split a task line and a heading at a tab, hiding what followed ----------------------
# The bash door passed its findings through a tab-separated pipe: a checklist line with a tab in it was reported cut
# at the tab, one that began with a tab was reported as nothing (and so let through unproven), and a heading with a
# tab lost its proof word. The contract says every checklist line states its proof; these hold the door to it.

def test_a_tab_hides_no_unproven_line(tmp_path):
    body = _HEALTHY.replace(" (each line's proof: a test that fails without it)", "")
    r = _lint(tmp_path, body.replace("- [ ] one", "\t- [ ] one\tand two"))
    assert r.returncode == 1 and "a checklist line states no proof: '\t- [ ] one\tand two'\n" in r.stderr
    assert _lint(tmp_path, body.replace("- [ ] one", "\t- [ ] one, proof: test_one")).returncode == 0


def test_a_tab_heading_keeps_its_proof(tmp_path):
    body = _HEALTHY.replace("## Checklist (each line's proof: a test that fails without it)",
                            "## Checklist\t(each line's proof: a test that fails without it)")
    assert _lint(tmp_path, body).returncode == 0
    assert _lint(tmp_path, body.replace("proof", "roof")).returncode == 1


