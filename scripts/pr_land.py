"""pr_land — the governor's merge door for a goal's PR. What the change touches decides whether it lands (module-routine.md, Landing).

Run through scripts/pr-land.sh (the name scripts/tracker-guard.sh denies raw `gh pr merge` for). Land: no hold, and the PR squash-merges
into one commit: its subject the PR's title, its message the PR body exactly as this door leaves it (one text, written to the PR too). The
goal's branch stays on origin: no branch is deleted. Hold: a decision question scripts/danger.py reads; nothing merges, the PR gets
`needs-maintainer`, its Decision gives one plain sentence per question, the same description is written to a file beside the governor log,
and the maintainer's ready `gh pr merge` command prints: the governor resolves no hold. The signals (authority, harm), what danger.py flags
and a test group run whole over CPU_FLAG_PERCENT of its budget (tests/budget.py, as main has it) print to the governor and reach no body
or label: a review they trigger happens before landing. `--record` holds a PR the governor distrusts. The suite is the gate (Actions
stays off): it runs on origin/main's tip with the goal's commits cherry-picked on, in a throwaway worktree: the product group always, the
tooling group's mapped test files (scripts/tooling_map.py) for what the PR changed and what main gained since its merge base, each
connector member the PR touches. The Outcome the Verified line keeps carries each group's CPU from the suite's own `suite:` line; the product
figure and a whole tooling run's are kept beside the governor log, so the next landing's sentence names its delta (a mapped subset's CPU
shows in the Outcome only). It selects the tests by main's pytest settings, never the PR's own (a PR's `testpaths` could hollow the run).
"""
# `--dry-run` is the landing preview: every check runs and what it would do prints; nothing is written.
# Before merging, main must still be the tip it tested, and the merge pins the head with --match-head-commit, so nothing untested lands.
# The merge goes first and the PR's body after it: a merge gh refuses leaves nothing written, and the edit budget whole for the rerun.

from __future__ import annotations

import ast
import json
import re
import shlex
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pr_door
import pr_open
import tooling_map
from pr_door import (HERE, LANDING_SLOT, MAX_BODY_EDITS, NEUTRAL, Proc, Refusal, Scratch, Shell, Signals, Usage, closing, edits_spent, emit,
                     hold_line, lf, need, relay, word_count)

# The two groups of the suite, as `-m` expressions (a second -m replaces addopts' own).
PRODUCT_MARK = 'not tooling and not real_inference'
TOOLING_MARK = 'tooling and not real_inference'
GROUPS = ("product", "tooling")  # tests/budget.py's two groups
# The referee layer, as git pathspecs from the root: what hooks and doors run from the main checkout.
REFEREE_PATHS = ("scripts", ".githooks", ".claude", ".mcp.json", "kinds.toml")
MAX_DECISION_WORDS = 300
CPU_FLAG_PERCENT = 85  # a group above this share of its budget is printed to the governor
HOLD_LABEL = "needs-maintainer"
# What --outcome takes; the Verified line carries it with the CPU of the groups the landing ran.
OUTCOME_RE = '^Outcome: findings=[0-9]+ bounces=[0-9]+ mutation=(killed|survived|none) fixes=([0-9]+|-) minutes=[0-9]+$'
NOT_HELD = "Not held: no decision question applies."  # what a landing with no question leaves in `## Decision`
MEMBER_KINDS = ("adapters", "providers")  # the connector kinds the workspace has (pyproject.toml; tests/test_pr_land.py keeps them equal)
CPU_FILE = "landing-cpu.jsonl"  # beside the governor log: one line per landing

USAGE = """usage:
  pr-land.sh <pr> --outcome "<line>" [--dry-run]
  pr-land.sh <pr> --outcome "<line>" --record --decision-file <f> [--dry-run]
"""
_LABEL = re.compile(r"(?:Question|Context|Options|Recommendation): ")


@dataclass
class Args:
    pr: str
    outcome: str = ""
    decision_file: str = ""
    record: bool = False
    dry: bool = False


# --- arguments ---------------------------------------------------------------------------------------


def parse(argv: list[str]) -> Args:
    if not argv:
        raise Usage
    if not re.fullmatch("[0-9]+", argv[0]):
        raise Refusal(f"PR must be a number, got '{argv[0]}'.")
    args, rest = Args(argv[0]), iter(argv[1:])
    for flag in rest:
        if flag in ("--outcome", "--decision-file"):
            if (value := next(rest, None)) is None:
                raise Usage
            setattr(args, flag[2:].replace("-", "_"), value)
        elif flag in ("--record", "--dry-run"):
            setattr(args, flag[2:].replace("-run", ""), True)
        else:
            raise Usage
    return args


def check_args(args: Args, read_file) -> str:
    """The refusals that need no repository, in the order the door gives them; the decision file's text ("" when the
    door takes none). `read_file` gives a file's text, or None when there is no such file."""
    if not args.outcome:
        raise Refusal('--outcome "<line>" is required: the unit\'s record, e.g.\n'
                      "  Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95")
    if not re.fullmatch(OUTCOME_RE, args.outcome):
        raise Refusal(f"--outcome is malformed: '{args.outcome}'\n"
                      "  expected: Outcome: findings=<n> bounces=<n> mutation=<killed|survived|none> fixes=<PR number or -> minutes=<n>")
    if not args.record:
        if args.decision_file:
            raise Refusal("--decision-file goes with --record.")
        return ""
    if not args.decision_file:
        raise Refusal("--record needs --decision-file <f>: the decision.")
    text = read_file(args.decision_file)
    if text is None:
        raise Refusal(f"no such file: {args.decision_file}")
    check_decision(args.decision_file, text)
    return text


def check_decision(path: str, text: str) -> None:
    """One part each, in this order: the maintainer reads four labels, not prose."""
    found = "".join(m[0] for m in (_LABEL.match(line) for line in text.split("\n")) if m)
    want = "Question: Context: Options: Recommendation: "
    if found != want:
        raise Refusal(f"{path} must hold one each of {want.replace(' ', ', ')} at the start of a line, in that order.")
    if word_count(text) > MAX_DECISION_WORDS:
        raise Refusal(f"the decision is over {MAX_DECISION_WORDS} words: the maintainer reads it, so cut it to what decides.")
    if heading := next((line for line in text.split("\n") if re.match(r" {0,3}#{1,6}(?:[ \t]|$)", line)), None):
        raise Refusal(f"{path} has a line that is a markdown heading ({heading.strip()!r}): it would open a section of the PR body, so cut its `#`.")


# --- the PR body ---------------------------------------------------------------------------------------


def _shape(body: str):
    """(lines, d, v): where `## Decision` and `## Verified` sit in a body this door wrote, else None. Such a body starts `Refs #N` (the goal
    report and the goal end's citations find a goal's PRs by that line), holds a line in `## Decision`, and has `## Verified` next, with a line."""
    lines = body.split("\n")
    try:
        d, v = lines.index("## Decision"), lines.index("## Verified")
    except ValueError:
        return None
    between = lines[d + 1:v]
    sound = (re.fullmatch(r"Refs #[0-9]+", lines[0]) and any(line.strip() for line in between) and not any(line.startswith("## ") for line in between)
             and v + 1 < len(lines) and lines[v + 1].strip() and not lines[v + 1].startswith("## "))
    return (lines, d, v) if sound else None


def is_held(body: str) -> bool:
    """Did a landing hold this body? What the door wrote into `## Decision` says so: it is neither the slot nor the not-held sentence. The label
    is only the mark you can see: an agent may remove it, and the guard refuses a raw edit of the body."""
    lines, d, v = _shape(body)
    return [line for line in lines[d + 1:v] if line.strip()] not in ([LANDING_SLOT], [NOT_HELD])


def landed_body(body: str, verified: str, decision: str, decided: list[str]) -> str | None:
    """The body with the real decisions (`## Decided`: the issue's lines as they are now, none when it holds none), `## Decision` (the landing's
    lines alone: the slot, or what an earlier landing wrote) and the one line under `## Verified` replaced; None for a body this door did not
    write, so it refuses instead of passing. The text goes in as it is, backslashes included."""
    shape = _shape(body)
    if shape is None:
        return None
    lines, d, v = shape
    kept, skip = [], False
    for line in lines[:d]:  # everything before `## Decision`, but for an earlier `## Decided`
        skip = line == "## Decided" or (skip and not line.startswith("## "))
        if not skip:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    ruled = ["## Decided", *decided, ""] if decided else []
    return "\n".join([*kept, "", *ruled, "## Decision", *decision.split("\n"), "", lines[v], verified, *lines[v + 2:]])


# --- the PR's shape and checks -------------------------------------------------------------------------


@dataclass
class View:
    sha: str
    title: str  # the squash commit's subject
    body: str
    held: bool  # a landing held it: its body says so (`is_held`), or it carries the hold label
    repo: str  # owner/name, from the PR's URL: the maintainer's ready command names it ("" when the URL is no PR's)
    goal: str  # the goal issue's number, from the body's first line


def _or(value, default):
    """jq's `//`: the default for a missing or false value."""
    return default if value is None or value is False else value


def _jq(value) -> str:
    return "null" if value is None else "true" if value is True else "false" if value is False else str(value)


def check_view(pr: str, text: str) -> View:
    """`gh pr view`'s answer, held to what a landing needs, in the order the door checks it."""
    try:
        view = json.loads(text)
    except ValueError:
        view = None
    if not isinstance(view, dict):
        raise Refusal(f"could not read PR #{pr}: gh's answer is not a JSON object.")
    commits = len(_or(view.get("commits"), []))
    if commits < 1:
        raise Refusal(f"PR #{pr} has {commits} commits; a goal's PR holds at least one unit commit.")
    base = view.get("baseRefName")
    if base != "main":
        raise Refusal(f"PR #{pr} targets '{_jq(base)}', not main.")
    title = _or(view.get("title"), "")
    if not (isinstance(title, str) and title.strip()):
        raise Refusal(f"PR #{pr} reports no title: the squash commit's subject is the PR's title.")
    mergeable = view.get("mergeable")
    if mergeable != "MERGEABLE":
        raise Refusal(f"PR #{pr} is not mergeable (GitHub says: {_jq(mergeable)}).")
    sha = _or(view.get("headRefOid"), "")
    if not (isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha)):
        raise Refusal(f"PR #{pr} reports no head commit SHA.")
    # None reported is fine (Actions is off); any reported must be SUCCESS.
    bad = [f"  {_jq(_or(c.get('name'), c.get('context')))}: {_jq(_or(c.get('conclusion'), _or(c.get('state'), c.get('status'))))}"
           for c in _or(view.get("statusCheckRollup"), []) if _or(c.get("conclusion"), c.get("state")) != "SUCCESS"]
    if bad:
        raise Refusal(f"PR #{pr} has checks that are not SUCCESS:\n" + "\n".join(bad))
    body = lf(str(_or(view.get("body"), ""))).rstrip("\n")
    if landed_body(body, "x", "x", []) is None:  # the body must be one pr-open.sh wrote
        raise Refusal(f"PR #{pr}'s body lacks the first line `Refs #N`, a '## Decision' section, or a line under the '## Verified' after it: pr-open.sh did not write it.\n"
                      "  A goal's PR is opened with scripts/pr-open.sh <goal> --open, which generates the body.")
    labels = [label.get("name") for label in _or(view.get("labels"), []) if isinstance(label, dict)]
    where = re.fullmatch(r"https://[^/]+/([^/]+/[^/]+)/pull/[0-9]+", str(_or(view.get("url"), "")))
    return View(sha, title, body, HOLD_LABEL in labels or is_held(body), where[1] if where else "", body.split("\n", 1)[0].removeprefix("Refs #"))


def check_edits(pr: str, spent: int) -> None:
    if spent >= MAX_BODY_EDITS:
        raise Refusal(f"PR #{pr}'s body already took {spent} edits (cap {MAX_BODY_EDITS}): there is no edit left for the outcome.")


def stray_refusal(rc: int, out: str, err: str, checkout: Path | str) -> None:
    """kinds.py `untracked` prints the stray paths on stdout, one a line. Its stderr (the hint, a crash) and uv's own
    warnings are not paths. A non-zero exit with stdout is the stray refusal; one with no stdout is a failure to check,
    and the refusal shows its stderr, or says there was none."""
    out, err = out.rstrip("\n"), err.rstrip("\n")
    indent = lambda text: "\n".join(f"  {line}" for line in text.split("\n"))  # noqa: E731
    if rc and out:
        raise Refusal(f"the main checkout ({checkout}) holds untracked or ignored paths outside the allowlist ([tree] in kinds.toml); "
                      f"move each out of the checkout or delete it:\n{indent(out)}")
    if rc and err:
        raise Refusal(f"kinds.py untracked exited {rc}; its stderr:\n{indent(err)}")
    if rc:
        raise Refusal(f"kinds.py untracked exited {rc} with no output")


def drift_refusal(checkout: Path | str, drift: str) -> None:
    """Hooks and doors run from the main checkout: its referee layer must be origin/main's."""
    if drift.strip("\n"):
        raise Refusal(f"the main checkout ({checkout}) differs from origin/main in the referee layer:\n"
                      + "\n".join(f"  {line}" for line in drift.rstrip("\n").split("\n"))
                      + "\n  Hooks and doors run from that checkout: bring it level with origin/main (pull, or drop the change), then rerun.")


# --- what danger.py read: holds, flags, the mode ----------------------------------------------------------


def read_signals(pr: str, text: str) -> Signals:
    """scripts/danger.py `outcome`, refused when it says the header contradicts the diff."""
    found = pr_door.read_signals(text)
    if found.refused:
        raise Refusal(f"PR #{pr}'s header contradicts its diff: {found.refused}.\n"
                      "  Republish it with a type the diff allows (scripts/pr-open.sh --amend).")
    return found


def decide_mode(pr: str, args: Args, holds: list, held: bool) -> str:
    """record, hold or land (what danger.py flags decides no mode); a held PR (it carries the hold label) is merged by the maintainer, never landed here."""
    if args.record:
        return "record"
    if holds:
        return "hold"
    if held:
        raise Refusal(f"PR #{pr} was held for the maintainer and nothing the code reads holds it now: "
                      "the governor does not land it, the maintainer merges it with the command the hold printed once they have answered.")
    return "land"


# --- the suite's CPU: the Outcome's figures, the 85% flag, the delta ---------------------------------------


def suite_cpu(log: str, group: str) -> float | None:
    """The CPU seconds of a group on the suite's own `suite: <group> <s>s CPU ...` line (tests/budget.py); None when the log has none."""
    found = None
    for line in log.split("\n"):
        if line.startswith("suite: "):
            match = re.search(rf"\b{group} ([0-9]+(?:\.[0-9]+)?)s CPU\b", line)
            found = float(match[1]) if match else found
    return found


def cpu_tail(figures: dict[str, float | None]) -> str:
    """What the landing adds to the Outcome line: each group's CPU, `-` for one that did not run."""
    show = lambda value: "-" if value is None else f"{value:.1f}"  # noqa: E731
    return f" tooling={show(figures.get('tooling'))} product={show(figures.get('product'))}"


def read_budgets(text: str) -> dict[str, float]:
    """tests/budget.py's `CPU_SECONDS = {PRODUCT: 80.0, TOOLING: 170.0}` as {group: seconds}, read from the source (the
    module imports pytest)."""
    names, table = {}, None
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                names[node.targets[0].id] = node.value.value
            elif node.targets[0].id == "CPU_SECONDS" and isinstance(node.value, ast.Dict):
                table = node.value
    found = {}
    for key, value in zip(table.keys if table else [], table.values if table else []):
        group = names.get(key.id) if isinstance(key, ast.Name) else getattr(key, "value", None)
        if group and isinstance(value, ast.Constant) and isinstance(value.value, (int, float)):
            found[group] = float(value.value)
    if not all(group in found for group in GROUPS):
        raise Refusal("could not read the CPU budgets of tests/budget.py (CPU_SECONDS), so the landing cannot tell what a group spent against.")
    return found


def cpu_flags(figures: dict[str, float | None], budgets: dict[str, float], last: dict[str, float]) -> list[str]:
    """A sentence for each group this landing leaves above CPU_FLAG_PERCENT of its budget: the group, its CPU, the budget
    and the delta from the last landing's figure for that group (or that there is none)."""
    out = []
    for group in GROUPS:
        now = figures.get(group)
        if now is None or now * 100 <= CPU_FLAG_PERCENT * budgets[group]:
            continue
        before = last.get(group)
        delta = "no earlier landing figure is recorded" if before is None else f"{now - before:+.1f} s from the last landing's {before:.1f} s"
        out.append(f"its {group} group spent {now:.1f} s CPU, over {CPU_FLAG_PERCENT}% of its {budgets[group]:g} s budget ({delta})")
    return out


def cpu_log(env: dict) -> Path:
    """Beside the governor log, found as tests/budget.py finds the suite lock: in $GOVLOG_DB's directory, else the default
    one under ~/.local/share (scripts/govlog.py `db_file`; tests/test_pr_land.py keeps the two equal)."""
    chosen = env.get("GOVLOG_DB")
    return (Path(chosen).expanduser().parent if chosen else Path.home() / ".local" / "share" / "loom-governor") / CPU_FILE


def last_figures(path: Path) -> dict[str, float]:
    """The last recorded figure of each group (a landing that did not run a group whole records none for it)."""
    last: dict[str, float] = {}
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except OSError:
        return last
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        for group in GROUPS:
            value = record.get(group) if isinstance(record, dict) else None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                last[group] = float(value)
    return last


def record_figures(path: Path, pr: str, sha: str, base: str, figures: dict[str, float | None]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pr": int(pr), "head": sha, "main": base,
             **{group: figures.get(group) for group in GROUPS}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


# --- what the landing writes --------------------------------------------------------------------------------


def flag_sentence_of(flags: list[str]) -> str:
    return "; ".join(flag for flag in flags if flag.strip())


def decision_of(mode: str, hold_lines: str, decision_text: str) -> str:
    """What `## Decision` holds after a landing (the goal report reads it): a line each, none blank, never a pending slot."""
    text = {"hold": hold_lines, "record": f"{hold_lines}\n{decision_text}", "land": NOT_HELD}[mode]
    return "\n".join(line for line in text.split("\n") if line.strip())


def labels_of(mode: str) -> list[str]:
    """The `gh pr edit` flags that set the labels: only a hold has one. Nothing a flag says is a label."""
    return ["--add-label", HOLD_LABEL] if mode in ("hold", "record") else []


def hold_lines_of(holds: list) -> str:
    return "\n".join(hold_line(letter, sentence) for letter, sentence in holds if f"{letter}{sentence}".strip())


def signal_lines(signals: Signals, flag_sentence: str) -> list[str]:
    """What the governor sees of a landing and no body carries: the authority and harm signals, and what danger.py and the CPU flag name."""
    return [f"  signals: {signals.authority}", f"           {signals.harm}", *([f"  triggers: {flag_sentence}"] if flag_sentence else [])]


def dry_run(pr: str, mode: str, *, verified: str, decision: str, labels: list, merge_cmd: str, described: Path) -> list[str]:
    """What a dry run prints, besides the signals: the landing, written nowhere."""
    lines = [f"pr-land: dry run — every check passed for PR #{pr} ({mode}). Would:", f"  verified: {verified}",
             *(f"  decision: {line}" for line in decision.split("\n"))]
    lines += [f"  labels:  {' '.join(labels)}"] if labels else []
    if mode == "land":
        return lines + [f"  merge:   {merge_cmd}"]
    return lines + [f"  write:   {described}", f"  record:  the maintainer then runs: {merge_cmd}"]


# --- the landing ---------------------------------------------------------------------------------------------


def tail(log: str, lines: int = 1) -> str:
    return "\n".join(log.rstrip("\n").split("\n")[-lines:])


class Landing:
    """One landing: the process-bound steps, in the order the door takes them; each decision is a function above."""

    def __init__(self, args: Args, shell: Shell, decision: str):
        self.args, self.shell, self.decision = args, shell, decision
        self.pr = args.pr

    def say(self, text: str) -> None:
        emit(sys.stdout, text + "\n")

    def group(self, *argv: str, failing: str) -> str:
        """One suite run in the tree. A caller's venv must not leak in: the tree gets its own .venv from the cache. Nor does
        DOOR_UV, the wrapper's name for the runner: a test of the doors would take it over the stub it was given."""
        env = {k: v for k, v in self.shell.env.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "DOOR_UV")}
        env["LOOM_SUITE_REPORT"] = "1"  # tests/budget.py: the CPU line for a partial run too (the mapped tooling files)
        done = self.shell.run([self.shell.uv_bin, "run", "--offline", *argv], cwd=self.wt, env=env, merge=True)
        if done.returncode:
            emit(sys.stderr, tail(done.stdout, 40) + "\n")
            raise Refusal(failing)
        return done.stdout

    def main_tip(self) -> str:
        if self.shell.git("fetch", "-q", "origin", "main").returncode:
            raise Refusal("could not fetch main from origin.")
        return need(self.shell.git("rev-parse", "FETCH_HEAD"))

    def main_text(self, path: str, why: str) -> str:
        shown = self.shell.git("show", f"{self.base}:{path}")
        if shown.returncode:
            raise Refusal(f"cannot read {path} at main {self.base[:7]}, so the landing cannot tell {why}.")
        return shown.stdout

    def marked(self, path: str) -> bool:
        """Does a test file carry the `tooling` marker, as the PR leaves it or as main has it (so a deleted one counts)?"""
        texts = (self.shell.git("-C", str(self.wt), "show", f"HEAD:{path}").stdout, self.shell.git("-C", str(self.wt), "show", f"{self.base}:{path}").stdout)
        return any("mark.tooling" in text for text in texts)

    def changed(self, own: list[str]) -> list[str]:
        """The PR's own diff, then what main gained since the PR's merge base: a rule that landed on main after the fork
        runs the tests it maps to."""
        gained = self.shell.git("-C", str(self.wt), "diff", "--name-only", "--no-renames", "-z", self.fork, self.base)
        if gained.returncode:
            raise Refusal(f"could not list what main gained since PR #{self.pr} forked.")
        return own + [name for name in gained.stdout.split("\0") if name and name not in own]

    def members(self, own: list[str]) -> list[tuple[str, str]]:
        """Every connector member the PR touches, and a kit's whole seam: (directory, package) of each with a suite."""
        dirs = sorted({m[1] for name in own if (m := re.match(rf"(connectors/(?:{'|'.join(MEMBER_KINDS)})/[^/]+)/", name))})
        for directory in list(dirs):
            if directory.endswith("/kit"):
                parent = self.wt / Path(directory).parent
                dirs += [f"{Path(directory).parent}/{sub.name}" for sub in sorted(parent.iterdir()) if sub.is_dir()] if parent.is_dir() else []
        found = []
        for directory in sorted(set(dirs)):
            if not ((self.wt / directory / "pyproject.toml").is_file() and (self.wt / directory / "tests").is_dir()):
                continue
            named = re.search(r'^name[ \t]*=[ \t]*"([^"]+)"', (self.wt / directory / "pyproject.toml").read_text(encoding="utf-8"), re.M)
            if not named:
                raise Refusal(f"{directory}/pyproject.toml has no [project] name: cannot run its suite.")
            found.append((directory, named[1]))
        return found

    def land(self) -> int:
        args, shell, pr = self.args, self.shell, self.pr
        # --- what the PR changes: the paths pick the suite groups and the member suites; danger.py reads what they mean.
        listed = shell.gh("pr", "diff", pr, "--name-only")
        if listed.returncode:
            emit(sys.stderr, listed.stderr)
            raise Refusal(f"could not read the diff of PR #{pr}.")
        own = [name for name in listed.stdout.split("\n") if name]
        fetched = shell.gh("pr", "view", pr, "--json", "commits,baseRefName,headRefOid,mergeable,statusCheckRollup,body,title,url,labels")
        if fetched.returncode:
            emit(sys.stderr, fetched.stderr)
            raise Refusal(f"could not read PR #{pr}.")
        self.view = view = check_view(pr, fetched.stdout)
        check_edits(pr, edits_spent(shell, pr))
        # The real decisions are the issue's as they are now: one added since `--open` reaches main's message.
        self.decided = pr_open.decided_of(pr_open.read_issue(shell, view.goal).body)

        # --- the main checkout holds nothing untracked outside the allowlist (kinds.toml [tree], ADR 0014).
        if not shell.which("uv"):
            raise Refusal("uv is not on PATH, and the tree check (scripts/kinds.py) runs through it.")
        # kinds.py needs Python 3.11 (tomllib): plain `uv`, not $UV, which names the suite's runner.
        stray = shell.run(["uv", "run", "--offline", "--no-project", "--python", ">=3.11", "python", HERE / "kinds.py", "untracked", shell.main_checkout])
        stray_refusal(stray.returncode, stray.stdout, stray.stderr, shell.main_checkout)

        # --- suite on what lands (main + the PR); every exit path removes the throwaway worktree and its temp dir.
        self.scratch = Scratch(shell, "pr-land.")
        self.tmp, self.wt = self.scratch.dir, self.scratch.wt
        try:
            return self.landing(own, view)
        finally:
            self.scratch.close()

    def landing(self, own: list[str], view: View) -> int:
        args, shell, pr, sha = self.args, self.shell, self.pr, view.sha
        self.base = base = self.main_tip()
        # The working tree is compared, so an unstaged edit counts as much as a commit main lacks.
        compared = shell.git("-C", str(shell.main_checkout), "diff", "--no-ext-diff", "--no-renames", "--name-only", base, "--", *REFEREE_PATHS)
        if compared.returncode:
            raise Refusal("could not compare the main checkout's referee layer with origin/main.")
        drift_refusal(shell.main_checkout, compared.stdout)
        if shell.git("fetch", "-q", "origin", f"refs/pull/{pr}/head").returncode:
            raise Refusal(f"could not fetch refs/pull/{pr}/head from origin.")
        fetched = need(shell.git("rev-parse", "FETCH_HEAD"))
        if fetched != sha:
            raise Refusal(f"origin's PR #{pr} head is {fetched} but GitHub reports {sha} — rerun once it settles.")
        self.scratch.add(base)
        # The tree is the PR's own, its pyproject.toml too: the suite is selected by main's pytest settings, from outside the tree (a PR's
        # `testpaths` or `addopts` could hollow the run). `--rootdir .` is the cwd as pytest sees it, which a symlinked TMPDIR spells otherwise.
        (self.tmp / "pytest-main.toml").write_text(self.main_text("pyproject.toml", "which tests the suite runs"), encoding="utf-8", errors="surrogateescape")
        self.pytest = ("pytest", "-c", str(self.tmp / "pytest-main.toml"), "--rootdir", ".")
        fork = shell.git("-C", str(self.wt), "merge-base", base, sha)
        if fork.returncode:
            raise Refusal(f"could not find where PR #{pr} forked from main ({base}).")
        self.fork = fork.stdout.strip()
        # The goal's commits go onto main's tip in branch order: the tree the squash merge will make.
        picked = shell.git("-C", str(self.wt), "-c", "user.name=pr-land", "-c", "user.email=pr-land@localhost", "cherry-pick", f"{self.fork}..{sha}")
        if picked.returncode:
            relay(Proc(0, "", picked.stdout + picked.stderr))
            raise Refusal(f"PR #{pr} does not apply cleanly onto main ({base}) — the units rebase and the governor republishes.")
        count = int(need(shell.git("-C", str(self.wt), "rev-list", "--count", f"{base}..HEAD")))

        # --- holds and flags over the commits as they land, by this script's own danger.py and fit (never the PR's copy: it cannot
        # move the line it is measured against). Several commits are one diff under no type, then each header against its own diff.
        mutation = re.search(r"mutation=(killed|survived|none)", args.outcome)[1]
        answered = shell.danger("--base", f"HEAD~{count}", "--head", "HEAD", "--mutation", mutation,
                                *(["--subject", NEUTRAL] if count > 1 else []), cwd=self.wt)
        if answered.returncode:
            raise Refusal("could not compute the holds and flags (scripts/danger.py).")
        signals = read_signals(pr, answered.stdout.rstrip("\n"))
        for back in range(count if count > 1 else 0):
            each = shell.danger("--base", f"HEAD~{back + 1}", "--head", f"HEAD~{back}", cwd=self.wt)
            if each.returncode:
                raise Refusal("could not compute the holds and flags (scripts/danger.py).")
            read_signals(pr, each.stdout.rstrip("\n"))
        mode = decide_mode(pr, args, signals.holds, view.held)
        if mode != "land" and not view.repo:
            raise Refusal(f"PR #{pr} reports no repository URL, so the maintainer's ready command cannot name it (gh pr merge -R).")
        # The budgets as main has them (this checkout may be stale on tests/budget.py): the PR's copy is never the line it is measured against.
        budgets = read_budgets(self.main_text("tests/budget.py", "what a group spent against"))
        everything = self.changed(own)  # the PR's diff, then what main gained since its merge base: asked before any suite runs

        # --- the suite
        self.say(f"pr-land: running the suite (product tests) on {sha} applied to main {base} ...")
        began = time.monotonic()
        log = self.group(*self.pytest, "-q", "-m", PRODUCT_MARK, failing=f"the suite fails on PR #{pr} ({sha} over main {base}) — not landing.")
        gate = f"suite green ({tail(log)}) on {sha[:7]} over main {base[:7]}"
        self.say(f"pr-land: suite green on {sha} over {base} in {int(time.monotonic() - began)}s: {tail(log)}")
        figures: dict[str, float | None] = {"product": suite_cpu(log, "product"), "tooling": None}
        if figures["product"] is None:
            raise Refusal(f"the suite for PR #{pr} printed no `suite: product <s>s CPU` line (tests/budget.py), so the landing has no figure to record: not landing.")

        # The tooling group: the mapped test files of what changed (the PR's diff and what main gained since the fork).
        picked_tests = tooling_map.select(everything, self.marked, lambda name: (self.wt / name).is_file())
        where = picked_tests.trigger + ("" if picked_tests.trigger in own else " (main gained it since the PR forked)")
        if picked_tests.runs:
            reach = "the whole group" if picked_tests.whole else f"{len(picked_tests.files)} of {len(tooling_map.mapped_files())} test files"
            self.say(f"pr-land: {where} runs the tooling tests ({reach}) ...")
            began = time.monotonic()
            log = self.group(*self.pytest, "-q", "-m", TOOLING_MARK, *picked_tests.files,
                             failing=f"the tooling tests fail on PR #{pr} ({sha} over main {base}) — not landing.")
            gate += f"; tooling tests green ({tail(log)}), run for {where} ({reach})"
            self.say(f"pr-land: tooling tests green in {int(time.monotonic() - began)}s: {tail(log)}")
            figures["tooling"] = suite_cpu(log, "tooling")
            if figures["tooling"] is None:
                raise Refusal(f"the tooling tests for PR #{pr} printed no `suite: tooling <s>s CPU` line (tests/budget.py), so the landing has no figure to record: not landing.")
        elif picked_tests.trigger:
            gate += f"; tooling tests not run: the test files the map names for {where} are not in the tree"
        else:
            gate += "; tooling tests not run: no changed path is a tooling trigger"

        # Member suites: every member the PR touches, and a kit's whole seam.
        green = ""
        for directory, package in self.members(own):
            self.say(f"pr-land: running the {package} suite ...")
            self.group("--package", package, *self.pytest, "-q", f"{directory}/tests",
                       failing=f"the {package} suite fails on PR #{pr} ({sha} over main {base}) — not landing.")
            green += f" {package}"
        if green:
            gate += f"; member suites green:{green}"

        # --- the CPU flags, the description, then land or hold
        log_file = cpu_log(shell.env)
        # A mapped subset's tooling CPU is no figure of the group: the Outcome shows it, only a whole-group run is judged and kept.
        judged = {**figures, "tooling": figures["tooling"] if picked_tests.whole else None}
        flag_sentence = flag_sentence_of(signals.flags + cpu_flags(judged, budgets, last_figures(log_file)))
        if self.main_tip() != base:
            raise Refusal("main moved during the run; re-run pr-land.")
        verified, hold_lines, labels = f"{gate}. {args.outcome}{cpu_tail(figures)}", hold_lines_of(signals.holds), labels_of(mode)
        decision = decision_of(mode, hold_lines, self.decision)
        new_body = landed_body(view.body, verified, decision, self.decided)  # the one text: the PR's body, and the squash commit's message
        if found := closing(f"{view.title}\n{new_body}"):
            raise Refusal(f"the description says '{found}', and GitHub would close that issue when the goal merges: say `Refs #N`.")
        described = log_file.with_name(f"landing-{re.sub('[^A-Za-z0-9._-]', '-', view.repo)}-{pr}.md")  # a hold's, for the maintainer's merge: per repository
        subject, pin = shlex.quote(view.title), f"--match-head-commit {sha}"
        ready = f"gh pr merge {pr} -R {shlex.quote(view.repo)} --squash --subject {subject} --body-file {shlex.quote(str(described))} {pin}"
        if args.dry:
            for line in (*dry_run(pr, mode, verified=verified, decision=decision, labels=labels, described=described,
                                  merge_cmd=ready if mode != "land" else f"gh pr merge {pr} --squash --subject {subject} --body <the description above> {pin}"),
                         *signal_lines(signals, flag_sentence)):
                self.say(line)
            return 0
        for line in signal_lines(signals, flag_sentence):
            self.say(line)
        if mode == "land":
            merged = shell.gh("pr", "merge", pr, "--squash", "--subject", view.title, "--body", new_body, "--match-head-commit", sha)
            relay(merged)
            if merged.returncode == 124:  # pr_door stopped a gh that never answered: the merge may have gone through
                raise Refusal(f"gh pr merge timed out (above): PR #{pr} may have merged, and this door wrote nothing. Look at it: if it merged, close its "
                              f"citations with `scripts/govlog.py cite --pr {pr} --text '<its body>'`; if not, rerun.")
            if merged.returncode:
                raise Refusal(f"gh pr merge failed (exit {merged.returncode}, above): nothing was written. Look at PR #{pr} before rerunning, "
                              "in case the merge went through.")
            edited = shell.gh("pr", "edit", pr, "--body", new_body)
            emit(sys.stderr, edited.stderr)
            self.after_merge(view, base, judged, log_file, new_body)
            self.say(f"pr-land: PR #{pr} landed as one squash commit.")
            if edited.returncode:
                raise Refusal(f"PR #{pr} landed, and its commit carries the description, but its body could not be rewritten to match: set it by hand.")
            return 0
        try:
            described.parent.mkdir(parents=True, exist_ok=True)
            described.write_text(new_body, encoding="utf-8", errors="surrogateescape")
        except OSError as exc:
            raise Refusal(f"could not write the description to {described} ({exc.strerror or exc}) — nothing was written.")
        edited = shell.gh("pr", "edit", pr, "--body", new_body, *labels)
        emit(sys.stderr, edited.stderr)
        if edited.returncode:
            described.unlink(missing_ok=True)
            raise Refusal(f"could not write PR #{pr}'s body and labels — nothing was merged.")
        self.say(f"pr-land: PR #{pr} recorded; it waits for the maintainer." if mode == "record" else f"pr-land: PR #{pr} held for the maintainer:")
        if mode == "hold":
            self.say("\n".join(f"  {line}" for line in hold_lines.split("\n")))
        self.say(f"  {ready}")
        return 0

    def after_merge(self, view: View, base: str, figures: dict, log_file: Path, new_body: str) -> None:
        """The PR has landed. Its figures are kept for the next landing's delta, and every `govlog <id>` in its body or
        commit message closes that finding or blocker (govlog.py cite, goal-loop.md). A log that cannot be written never
        un-merges: a warning. A hold the maintainer merges is closed at the goal's end (`run stop --reason done`)."""
        shell, pr = self.shell, self.pr
        try:
            record_figures(log_file, pr, view.sha, base, figures)
        except OSError as exc:
            emit(sys.stderr, f"pr-land: PR #{pr} landed, but its CPU figures were not recorded in {log_file} ({exc.strerror or exc}).\n")
        logged = shell.git("-C", str(self.wt), "log", "--format=%B%x00", f"{base}..HEAD").stdout  # each commit's message, NUL-ended
        messages = [message for message in logged.split("\0") if message.strip()]
        mentions = lambda text: any(re.search(r"govlog[ \t\r\f\v]+[0-9]", line) for line in text.split("\n"))  # noqa: E731
        if mentions(new_body + "\n") or any(mentions(message) for message in messages):  # govlog.py decides what counts; no such words, no process
            files = {"cite-body.txt": new_body + "\n", **{f"cite-message-{n}.txt": text for n, text in enumerate(messages)}}  # read apart: a fence left open in one swallows nothing in the other
            for name, text in files.items():
                (self.tmp / name).write_text(text, encoding="utf-8", errors="surrogateescape")
            cited = shell.run([HERE / "govlog.py", "cite", "--pr", pr, *(arg for name in files for arg in ("--file", self.tmp / name))])
            relay(cited)
            if cited.returncode:
                emit(sys.stderr, f"pr-land: PR #{pr} landed, but the entries it cites were not closed; run: scripts/govlog.py cite --pr {pr} --text '<its body>'\n")


def read_text(path: str) -> str | None:
    """A file's text with CRLF as LF, or None when it is no file."""
    target = Path(path)
    return lf(pr_door.text_of(target.read_bytes())) if target.is_file() else None


def main(argv: list[str] | None = None, shell: Shell | None = None) -> int:
    def work() -> int:
        args = parse(sys.argv[1:] if argv is None else list(argv))
        return Landing(args, shell or Shell(), check_args(args, read_text)).land()
    return pr_door.guarded("pr-land", USAGE, work)


if __name__ == "__main__":
    sys.exit(main())
