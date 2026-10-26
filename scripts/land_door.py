"""land_door — the governor's landing door: a goal's local branch folds into one commit on local main, and nothing is pushed.

Run through scripts/land.sh with the goal issue's number: `land.sh <N> --outcome "<line>" [--dry-run]` (ADR 0015). The goal's
units are the commits of `<base>..goal/<N>-<slug>` (unit_door.py's helpers find both). They fold into one commit, built with
`git commit-tree <goal tree> -p <base>`, whose message the issue's checklist, Decided lines, the decision questions and the
Verified lines make. The suite runs on that tree in a throwaway worktree: the product group always, the tooling files
tooling_map.py picks for what changed, each connector member the goal touches. Green, the main checkout moves to the commit with
`git reset --keep`, after a check that its HEAD is still the main tip read at the start. A fix after a failed demo is a new unit on
the goal branch; landing again replaces the unpushed commit, and its parent stays the goal's base. This door never fetches, pushes
or touches origin, and opens or edits no PR: the maintainer pushes after the demo. A finding a unit commit cites as `govlog <id>`
is closed by the landing, through `govlog.py cite --commit` (the goal commit and the main checkout).

A green landing then sweeps the clean unit worktrees and branches its commit names (never the goal branch). `--finish` refuses
unless origin's main holds the goal, then runs `worktrees.run_finish` for it. A cleanup that fails never fails a landing.
"""

from __future__ import annotations

import ast
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import door
import govlog
import kinds
import unit_door
import tooling_map
import worktrees
from door import HERE, NEUTRAL, Refusal, Scratch, Shell, Signals, Usage, closing, emit, hold_line, need, relay

# The two groups of the suite, as `-m` expressions (a second -m replaces addopts' own).
PRODUCT_MARK = 'not tooling and not real_inference'
TOOLING_MARK = 'tooling and not real_inference'
GROUPS = ("product", "tooling")  # tests/budget.py's two groups
MEMBER_KINDS = ("adapters", "providers")  # the connector kinds the workspace has (pyproject.toml; tests/test_land_suite.py keeps them equal)
CPU_FLAG_PERCENT = 85  # a group above this share of its budget is printed to the governor
CPU_FILE = "landing-cpu.jsonl"  # beside the governor log: one line per landing
# What --outcome takes; the Verified line keeps it with the CPU of the groups the landing ran.
OUTCOME_RE = '^Outcome: findings=[0-9]+ bounces=[0-9]+ mutation=(killed|survived|none) fixes=([0-9]+|-) minutes=[0-9]+$'
MAIN = unit_door.MAIN
USAGE = """usage:
  land.sh <issue-number> --outcome "<line>" [--dry-run]
  land.sh <issue-number> --finish
"""


@dataclass
class Args:
    issue: str
    outcome: str = ""
    dry: bool = False
    finish: bool = False


def parse(argv: list[str]) -> Args:
    """The arguments as given; a flag the door does not know, or one that lacks its value, is its usage. `--finish` takes no other flag."""
    if not argv:
        raise Usage
    if not re.fullmatch("[0-9]+", argv[0]):
        raise Refusal(f"issue must be a number, got '{argv[0]}'.")
    args, rest, seen = Args(argv[0]), iter(argv[1:]), []
    for flag in rest:
        seen.append(flag)
        if flag == "--outcome":
            if (value := next(rest, None)) is None:
                raise Usage
            args.outcome = value
        elif flag == "--dry-run":
            args.dry = True
        elif flag == "--finish":
            args.finish = True
        else:
            raise Usage
    if args.finish and len(seen) > 1:
        raise Usage
    return args


def check_args(args: Args) -> None:
    """The refusals that need no repository, in the order the door gives them."""
    if args.finish:
        return
    if not args.outcome:
        raise Refusal('--outcome "<line>" is required: the goal\'s record, e.g.\n'
                      "  Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95")
    if not re.fullmatch(OUTCOME_RE, args.outcome):
        raise Refusal(f"--outcome is malformed: '{args.outcome}'\n"
                      "  expected: Outcome: findings=<n> bounces=<n> mutation=<killed|survived|none> fixes=<n or -> minutes=<n>")


def unticked(tasks: list[unit_door.Task]) -> list[str]:
    """The checklist lines the goal still holds open: a landing needs every one ticked."""
    return [task.text for task in tasks if not task.ticked]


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


def dirty_refusal(checkout: Path | str, status: str) -> None:
    """Tracked changes in the main checkout refuse: the reset that moves main would carry them along or lose them."""
    if status.strip("\n"):
        raise Refusal(f"the main checkout ({checkout}) has tracked changes; commit, stash or drop them, then rerun:\n"
                      + "\n".join(f"  {line}" for line in status.rstrip("\n").split("\n")))


def read_signals(text: str) -> Signals:
    """scripts/danger.py `outcome`, refused when it says the goal's header contradicts its diff."""
    found = door.read_signals(text)
    if found.refused:
        raise Refusal(f"the goal's header contradicts its diff: {found.refused}.")
    return found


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
    one under ~/.local/share (scripts/govlog.py `db_file`; tests/test_land_suite.py keeps the two equal)."""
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


def record_figures(path: Path, number: str, sha: str, base: str, figures: dict[str, float | None]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "goal": int(number), "head": sha, "main": base,
             **{group: figures.get(group) for group in GROUPS}}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def signal_lines(signals: Signals, flag_sentence: str) -> list[str]:
    """What the governor sees of a landing: the authority and harm signals, and what danger.py and the CPU flag name."""
    return [f"  signals: {signals.authority}", f"           {signals.harm}", *([f"  triggers: {flag_sentence}"] if flag_sentence else [])]


def decision_lines(signals: Signals) -> list[str]:
    """The `## Decision` lines: the decision questions danger.py asks, in the hold format; `none` when no question applies."""
    return [hold_line(letter, sentence) for letter, sentence in signals.holds if f"{letter}{sentence}".strip()] or ["none"]


def goal_message(number: str, title: str, texts: list[str], decided: list[str], decision: list[str], verified: list[str],
                 units: list[str]) -> str:
    """The goal's one commit message (ADR 0015): the header, `Refs` (never `Closes`: the goal closes at demo acceptance), what Loom now
    does, the issue's Decided lines, the Decision and Verified sections, then one paragraph of `Unit:` lines and `Goal: N`."""
    body = [f"goal(#{number}): {title}", "", f"Refs #{number}", "", "## What Loom now does", *[f"- {text}" for text in texts], ""]
    if decided:
        body += ["## Decided", *decided, ""]
    body += ["## Decision", *decision, "", "## Verified", *verified, "", *[f"Unit: {unit}" for unit in units], f"Goal: {number}"]
    return "\n".join(body) + "\n"


def tail(log: str, lines: int = 1) -> str:
    return "\n".join(log.rstrip("\n").split("\n")[-lines:])


class Landing:
    """One landing: the process-bound steps, in the order the door takes them; each decision is a function above."""

    def __init__(self, args: Args, shell: Shell):
        self.args, self.shell, self.number = args, shell, args.issue

    def say(self, text: str) -> None:
        emit(sys.stdout, text + "\n")

    def git(self, *args: str) -> door.Proc:
        return self.shell.git("-C", str(self.checkout), *args)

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

    def base_text(self, path: str, why: str) -> str:
        shown = self.git("show", f"{self.base}:{path}")
        if shown.returncode:
            raise Refusal(f"cannot read {path} at the goal's base {self.base[:7]}, so the landing cannot tell {why}.")
        return shown.stdout

    def marked(self, path: str) -> bool:
        """Does a test file carry the `tooling` marker, as the goal's commit has it or as the base has it (so a deleted one counts)?"""
        texts = (self.shell.git("-C", str(self.wt), "show", f"{self.commit}:{path}").stdout,
                 self.shell.git("-C", str(self.wt), "show", f"{self.base}:{path}").stdout)
        return any("mark.tooling" in text for text in texts)

    def members(self, changed: list[str]) -> list[tuple[str, str]]:
        """Every connector member the goal touches, and a kit's whole seam: (directory, package) of each with a suite."""
        dirs = sorted({m[1] for name in changed if (m := re.match(rf"(connectors/(?:{'|'.join(MEMBER_KINDS)})/[^/]+)/", name))})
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

    def cleanup_inputs(self) -> dict:
        """What worktrees.py needs of this door's process: the main checkout, the session's directory, the kinds allowlist (ADR 0014),
        the governor log (GOVLOG_DB as the shell's environment names it) and the temp directory the doors use (TMPDIR)."""
        return {"repo": self.shell.main_checkout, "here": Path.cwd(), "allow": kinds.load_manifest(kinds.default_manifest_path()).allow,
                "db": govlog.db_file(self.shell.env.get("GOVLOG_DB")), "tmp": self.shell.env.get("TMPDIR") or "/tmp"}

    def finish(self) -> int:
        """`land.sh <N> --finish`: a pushed goal's cleanup. It refuses until origin's main, as this clone holds it, has the goal's commit;
        then the goal branch, the units its commit names and the stale scratch go (worktrees.run_finish), and nothing else moves."""
        if not unit_door.pushed(self.shell, self.number):
            raise Refusal(f"goal #{self.number} is not pushed: origin's {MAIN}, as this clone holds it, has no commit for it. After the demo, "
                          f"the maintainer pushes (git push origin {MAIN}); then rerun land.sh {self.number} --finish.")
        inputs = self.cleanup_inputs()
        report = worktrees.run_finish(goal=self.number, **inputs)
        for line in worktrees.render(report, inputs["repo"]):
            self.say(f"land: finish: {line}")
        return 0

    def clean_up(self) -> None:
        """After a landing: the clean worktrees and branches its goal commit's `Unit:` lines name (worktrees.run_sweep, the sweep's own
        rule), and the goal branch kept while origin lacks it. A cleanup that fails is reported: the landing has already happened."""
        inputs = self.cleanup_inputs()
        try:
            lines = worktrees.render(worktrees.run_sweep(goal=self.number, **inputs), inputs["repo"])
        except Exception as exc:  # noqa: BLE001 — a cleanup failure must never fail the landing it follows
            lines = [f"note: the cleanup did not run ({type(exc).__name__}: {' '.join(str(exc).split())[:100]})"]
        for line in lines:
            self.say(f"land: cleanup: {line}")

    def land(self) -> int:
        args, shell, number = self.args, self.shell, self.number
        if args.finish:
            return self.finish()
        # --- the goal: its issue (checklist, title, Decided lines) and its local branch.
        issue = unit_door.read_issue(shell, number)
        tasks = unit_door.checklist(issue.body)
        if open_lines := unticked(tasks):
            raise Refusal(f"goal #{number} has checklist lines not ticked; a landing needs every one ticked:\n"
                          + "\n".join(f"  - [ ] {line}" for line in open_lines))
        found = unit_door.local_goal(shell, number)
        if found is None:
            raise Refusal(f"no local branch holds goal #{number} (goal/{number}-<slug>): nothing to land; a goal's first unit makes it.")
        self.goal, tip = found
        if unit_door.pushed(shell, number):
            raise Refusal(f"goal #{number} is pushed: origin's main holds its commit. A follow-up is a new goal.")

        # --- the main checkout: on main, no tracked changes, nothing untracked outside the allowlist (kinds.toml [tree], ADR 0014).
        self.checkout = checkout = shell.main_checkout
        on = self.git("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
        if on != MAIN:
            raise Refusal(f"the main checkout ({checkout}) is on '{on or 'a detached HEAD'}', not {MAIN}: check out {MAIN}, then rerun.")
        status = self.git("status", "--porcelain", "--untracked-files=no")
        if status.returncode:
            raise Refusal(f"could not read the status of the main checkout ({checkout}).")
        dirty_refusal(checkout, status.stdout)
        if not shell.which("uv"):
            raise Refusal("uv is not on PATH, and the tree check (scripts/kinds.py) runs through it.")
        # kinds.py needs Python 3.11 (tomllib): plain `uv`, not $UV, which names the suite's runner.
        stray = shell.run(["uv", "run", "--offline", "--no-project", "--python", ">=3.11", "python", HERE / "kinds.py", "untracked", checkout])
        stray_refusal(stray.returncode, stray.stdout, stray.stderr, checkout)

        # --- the base: main's tip, or its parent once main is this goal's own landed commit (a re-landing replaces that commit).
        self.main_tip = need(self.git("rev-parse", "--verify", f"refs/heads/{MAIN}"))
        self.base = unit_door.goal_base(shell, number)
        if shell.git("merge-base", "--is-ancestor", self.base, tip).returncode:
            raise Refusal(f"local {MAIN} moved past goal #{number}'s base ({self.base[:7]}): the goal's units do not start from main's tip. "
                          f"Make a unit that rebases them onto {MAIN}, then rerun.")
        units = unit_door.read_units(shell, tip, self.base)
        if not units:
            raise Refusal(f"{self.goal} holds no commit above its base ({self.base[:7]}): nothing to land.")
        unit_door.door_made(units, self.goal, number)

        self.scratch = Scratch(shell, "land.")
        self.tmp, self.wt = self.scratch.dir, self.scratch.wt
        try:
            return self.landing(args, issue, tasks, tip, units)
        finally:
            self.scratch.close()

    def landing(self, args: Args, issue: unit_door.Issue, tasks: list[unit_door.Task], tip: str, units: list[unit_door.UnitCommit]) -> int:
        shell, number, checkout = self.shell, self.number, self.checkout
        texts = [task.text for task in tasks]
        names = [unit.unit for unit in units]
        decided = unit_door.decided_of(issue.body)
        mutation = re.search(r"mutation=(killed|survived|none)", args.outcome)[1]

        # The goal's tree, as a provisional commit on the base: the suite runs in a worktree checked out at it.
        tree = need(shell.git("rev-parse", f"{tip}^{{tree}}"))
        provisional_message = goal_message(number, issue.title, texts, decided, ["none"], ["pending (the suite runs on this tree)"], names)
        if found := closing(provisional_message):
            raise Refusal(f"goal #{number}'s text holds the closing keyword '{found}': GitHub would close that issue when the text reaches main. "
                          f"Write `Refs #{number}` in its place, then rerun.")
        provisional = goal_commit(shell, self.tmp, tree, self.base, provisional_message)
        self.commit = provisional
        self.scratch.add(provisional)
        danger = shell.danger("--base", self.base, "--head", tip, "--mutation", mutation, "--subject", NEUTRAL)
        if danger.returncode:
            raise Refusal("could not compute the decision questions and flags (scripts/danger.py).")
        signals = read_signals(danger.stdout.rstrip("\n"))

        # --- the suite, on the tree the landing would land
        self.base_settings = self.base_text("pyproject.toml", "which tests the suite runs")
        (self.tmp / "pytest-main.toml").write_text(self.base_settings, encoding="utf-8", errors="surrogateescape")
        self.pytest = ("pytest", "-c", str(self.tmp / "pytest-main.toml"), "--rootdir", ".")
        changed = [name for name in shell.git("-C", str(self.wt), "diff", "--name-only", "--no-renames", "-z", self.base, provisional).stdout.split("\0")
                   if name]
        self.say(f"land: running the suite (product tests) on goal #{number} ({provisional[:7]}) over {MAIN} {self.base[:7]} ...")
        began = time.monotonic()
        log = self.group(*self.pytest, "-q", "-m", PRODUCT_MARK, failing=f"the suite fails on goal #{number} — not landing.")
        gate = f"suite green ({tail(log)}) on {provisional[:7]} over {MAIN} {self.base[:7]}"
        self.say(f"land: suite green in {int(time.monotonic() - began)}s: {tail(log)}")
        figures: dict[str, float | None] = {"product": suite_cpu(log, "product"), "tooling": None}
        if figures["product"] is None:
            raise Refusal(f"the suite for goal #{number} printed no `suite: product <s>s CPU` line (tests/budget.py), so the landing has no "
                          "figure to record: not landing.")

        picked = tooling_map.select(changed, self.marked, lambda name: (self.wt / name).is_file())
        where = picked.trigger or "no changed path"
        if picked.runs:
            reach = "the whole group" if picked.whole else f"{len(picked.files)} of {len(tooling_map.mapped_files())} test files"
            self.say(f"land: {where} runs the tooling tests ({reach}) ...")
            began = time.monotonic()
            log = self.group(*self.pytest, "-q", "-m", TOOLING_MARK, *picked.files,
                             failing=f"the tooling tests fail on goal #{number} — not landing.")
            gate += f"; tooling tests green ({tail(log)}), run for {where} ({reach})"
            self.say(f"land: tooling tests green in {int(time.monotonic() - began)}s: {tail(log)}")
            figures["tooling"] = suite_cpu(log, "tooling")
            if figures["tooling"] is None:
                raise Refusal(f"the tooling tests for goal #{number} printed no `suite: tooling <s>s CPU` line (tests/budget.py): not landing.")
        else:
            gate += "; tooling tests not run: no changed path is a tooling trigger"
        green = ""
        for directory, package in self.members(changed):
            self.say(f"land: running the {package} suite ...")
            self.group("--package", package, *self.pytest, "-q", f"{directory}/tests",
                       failing=f"the {package} suite fails on goal #{number} — not landing.")
            green += f" {package}"
        if green:
            gate += f"; member suites green:{green}"

        # --- the CPU flags, then the landing's own message: the Verified lines hold the suite and the Outcome line
        budgets = read_budgets(self.base_text("tests/budget.py", "what a group spent against"))
        log_file = cpu_log(shell.env)
        # A mapped subset's tooling CPU is no figure of the group: the Outcome shows it, only a whole-group run is judged and kept.
        judged = {**figures, "tooling": figures["tooling"] if picked.whole else None}
        flags = [*signals.flags, *cpu_flags(judged, budgets, last_figures(log_file))]
        flag_sentence = "; ".join(flag for flag in flags if flag.strip())
        verified = [gate + ".", f"{args.outcome}{cpu_tail(figures)}"]
        message = goal_message(number, issue.title, texts, decided, decision_lines(signals), verified, names)
        final = goal_commit(shell, self.tmp, tree, self.base, message)

        if self.checked_main() != self.main_tip:
            raise Refusal(f"local {MAIN} moved during the run; rerun land.sh {number}.")
        if args.dry:
            for line in (f"land: dry run — every check passed for goal #{number}. Would land {final[:7]} on local {MAIN}; nothing moves.",
                         *(f"  decision: {line}" for line in decision_lines_text(message)),
                         *signal_lines(signals, flag_sentence)):
                self.say(line)
            return 0

        # --- land: the main checkout moves to the goal's commit, only while its HEAD is still the tip read at the start
        if self.checked_main() != self.main_tip:
            raise Refusal(f"local {MAIN} moved during the run; rerun land.sh {number}.")
        moved = self.git("reset", "--keep", final)
        relay(moved)
        if moved.returncode:
            raise Refusal(f"could not move local {MAIN} to {final[:7]} (git reset --keep, above): nothing landed; look at the main checkout.")
        try:
            record_figures(log_file, number, final, self.base, figures)
        except OSError as exc:
            emit(sys.stderr, f"land: goal #{number} landed, but its CPU figures were not recorded in {log_file} ({exc.strerror or exc}).\n")
        self.say(f"land: landed goal #{number} as {final[:7]} on local {MAIN}; nothing pushed.")
        for line in decision_lines_text(message):
            self.say(f"  {line}")
        for line in signal_lines(signals, flag_sentence):
            self.say(line)
        self.say(f"after the demo, the maintainer pushes: git push origin {MAIN}")
        self.close_findings(final, message, units)
        self.clean_up()
        return 0

    def checked_main(self) -> str:
        """The main checkout's HEAD now, which the landing compares with the tip it read first (the lease)."""
        return need(self.git("rev-parse", "--verify", "HEAD"))

    def close_findings(self, final: str, message: str, units: list[unit_door.UnitCommit]) -> None:
        """Every `govlog <id>` in the goal's message or a unit's is closed by the landing, naming the goal commit (govlog.py cite). A log
        that cannot be written never un-lands: a warning."""
        files = []
        for number, text in enumerate([message, *(unit.message for unit in units)]):
            if "govlog" in text:
                path = self.tmp / f"cite-{number}.txt"
                path.write_text(text, encoding="utf-8", errors="surrogateescape")
                files += ["--file", str(path)]
        if not files:
            return
        cited = self.shell.run([HERE / "govlog.py", "cite", "--commit", final, "--repo", str(self.checkout), *files])
        relay(cited)
        if cited.returncode:
            emit(sys.stderr, f"land: goal #{self.number} landed, but the entries it cites were not closed; run: "
                             f"scripts/govlog.py cite --commit {final} --repo {self.checkout} --file <the goal's message>\n")


def goal_commit(shell: Shell, tmp: Path, tree: str, base: str, message: str) -> str:
    """The goal's commit: `commit-tree` (no hook runs) on the goal's base, from a message file."""
    path = tmp / "goal-message.txt"
    path.write_text(message, encoding="utf-8", errors="surrogateescape")
    return need(shell.git("commit-tree", tree, "-p", base, "-F", str(path)))


def decision_lines_text(message: str) -> list[str]:
    """The lines under `## Decision` of a goal message, up to the next section."""
    lines = message.split("\n")
    start = lines.index("## Decision") + 1
    end = next(i for i in range(start, len(lines)) if lines[i].startswith("## "))
    return [line for line in lines[start:end] if line.strip()]


def main(argv: list[str] | None = None, shell: Shell | None = None) -> int:
    def work() -> int:
        args = parse(sys.argv[1:] if argv is None else list(argv))
        check_args(args)
        return Landing(args, shell or Shell()).land()
    return door.guarded("land", USAGE, work)


if __name__ == "__main__":
    sys.exit(main())
