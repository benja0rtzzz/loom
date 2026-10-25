"""``work``: the dev loop's worker runs a unit (or a bounce of it) in its worktree and reports to the parent.

A worker child is handed a task or a bounce as observations; its model proposes `work` with that record's fields, and
this handler does the rest, none of it the model's word. It makes the unit's worktree under the checkout's
`.claude/worktrees/` on the unit's branch (cut from the goal branch's tip), has a harness work there, resuming the unit's session when
it has one, and reports with `report_to_parent`: the unit, its session, the paths the staged change touches (read from git, never
from the harness's words), those outside the lane's scope, the final message and the usage. A session that failed keeps its id, so
the next call resumes it. The worker's bundle picks the harness by the handler it names: `loom_devloop.worker:work` is Claude Code
with Loom's plugin loaded and the parent's events adapter as the hooks' target; `loom_devloop.worker:native.<coder>` is the native
harness (`loom.harness.native`) over the bundle `bundle.<coder>.yaml` in `BUNDLES`, whose `inference` block is its model: nothing
here names a model, a provider or a coder. Neither commits or pushes: Loom reads the change from git.
"""

from __future__ import annotations

import ast
import functools
import re
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loom.config import load_bundle
from loom.harness import ClaudeCodeHarness, Harness, HarnessRun, HarnessRunFailed, HarnessUnavailable, NativeHarness
from loom.tools.children import Parent, report_to_parent

from . import log, proc, records, sandbox
from .proc import DevloopError

__all__ = ["BUNDLES", "Choice", "native", "work"]

MODEL = "sonnet"
#: Where the loop's bundles sit in the checkout, which is where the command that starts the loop names its parent's: a native worker's
#: coder bundle is `bundle.<coder>.yaml` there, and `<coder>` is the bundle's, never this module's.
BUNDLES = Path("tests") / "bundles"
_CODER = re.compile(r"[a-z0-9][a-z0-9-]*")
_LIMIT = re.compile(r"usage limit|limit reached|rate limit", re.IGNORECASE)
_RESETS = re.compile(r"limit reached\s*\|\s*([0-9]{9,11})\b")  # Claude Code's own wording: "...usage limit reached|<epoch seconds>"

#: The sources of the rules a unit's commit must pass: the hook that checks the message, the door that composes the commit and
#: the manifest that holds the tests' limits. Each number below is read from its source when a task is written, never restated.
HOOK, DOOR, KINDS = Path(".githooks") / "commit-msg", Path("scripts") / "pr_open.py", Path("kinds.toml")
#: What a character of a line the door adds is worth in words: a floor, since prose runs about six characters to a word with its space.
CHARS_PER_WORD = 4

RULES = """Your change must pass the commit rules, and the publish door refuses a change that breaks them (`{hook}`, `{door}` and `{kinds}` hold them):
- The commit message is a header `type(#{goal}): title` (a lowercase type, this goal's number in parentheses, a colon and a space, the title), a blank line, then the body.
- The body has a `Why:` line and a `Risk:` line. A Risk line says what a wrong change breaks and what covers it, never a grade (`low`, `medium`, `high`).
- The hook counts the body in words, at most {cap}, and the door adds three lines under it that count too: `Unit: <branch>`, `Suite: <Loom's result, at most {suite} characters>`
  and `Mutation: <your mutation field, cut at {mutation} characters>`. At {chars} characters a word those take up to {lines} words, so write the body, the Why and Risk lines, in at most {budget} words.
- A test function's name is at most {names} characters.
- A closing keyword before an issue (close, fix, resolve and their forms) is refused: write `Refs #{goal}`."""
FIRST = """You are a module worker in the Loom repository. Your worktree is the current directory, on branch {unit}: goal #{goal}, lane {lane}.

Finish these checklist lines of goal #{goal}:
{lines}

Read docs/protocols/module-routine.md (it binds) and docs/modules/{lane}.md first. Work only here and stay inside the lane's scope
plus tests. Tests land with the code and are the gate: bring the test that fails without your change and the mutation that kills it,
and {tests}. Never commit or push, and touch no
network: Loom reads your staged change from git and publishes it.
{rules}
{findings}
{report}"""
FINDINGS = "\nThese findings already came back on this unit; fix each in this worktree:\n{findings}\n"
BOUNCE = """Your unit came back. Fix each finding below in this worktree, keep the tests and the mutation honest, and
{again} (the message may stay as it was).
{rules}
{findings}"""
CONTINUE = """Your last session on this unit ended before you reported. Continue the task where you stopped, and {again}.
{rules}"""
#: What a task says by the harness. Claude Code has a shell, so its task names the `uv` command, and it ends with one JSON object as its whole
#: final message. The native worker has no shell, only its `run_tests` capability, and reports in the output fields its bundle declares
#: (`message`, `covers`, `mutation`), which the harness hands back as the last emission's output: the driver holds their shape, not a prompt.
TESTS = "run the test files that cover it (uv run --offline pytest -q <files>), never the whole suite"
REPORT = """End with ONE JSON object as your whole final message, nothing around it:
{"message": "<the commit message>",
"covers": ["<a checklist line above, verbatim>"], "mutation": "<the one change that made your main test fail, and that test>"}"""
AGAIN = "end with the same JSON object as your whole final message"
NATIVE_TESTS = "run run_tests, which runs the test files that cover your change and no others"
NATIVE_REPORT = """End by filling your output fields:
message: the commit message
covers: each checklist line above you finished, verbatim
mutation: the one change that made your main test fail, and that test"""
NATIVE_AGAIN = "fill the same output fields"


def source_text(root: Path, file: Path) -> str:
    try:
        return (root / file).read_text()
    except OSError as exc:
        raise DevloopError(f"the commit rules are read from {file} in the checkout, and {exc.strerror or exc}: {root / file}") from exc


def constant(root: Path, file: Path, name: str) -> int:
    """The whole number `name` is assigned in `file`'s top level: read, never imported (the doors are scripts, the hook has no suffix)."""
    try:
        tree = ast.parse(source_text(root, file))
    except SyntaxError as exc:
        raise DevloopError(f"{file} in the checkout is not Python to read {name} from: {exc}") from exc
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                break
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            break
    raise DevloopError(f"{file} in the checkout does not give {name} a whole number, which the commit rules for a worker are read from")


def commit_rules(root: Path, goal: int) -> str:
    """The commit rules a unit's change must pass, stated for the worker from their sources in the checkout. The body's budget is the
    hook's cap (or the door's, if lower) less the words of the lines the door adds: a `Unit:` line, a `Suite:` line and a `Mutation:`
    line, the two capped in characters and counted at `CHARS_PER_WORD`."""
    cap = min(constant(root, HOOK, "_MAX_BODY_WORDS"), constant(root, DOOR, "MAX_COMMIT_WORDS"))
    suite, mutation = constant(root, DOOR, "MAX_SUITE"), constant(root, DOOR, "MAX_MUTATION")
    try:
        names = tomllib.loads(source_text(root, KINDS))["kind"]["test"]["test_name_max"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise DevloopError(f"{KINDS} in the checkout does not give the test name limit (kind.test.test_name_max): {exc!r}") from exc
    lines = 2 + 1 + -(-suite // CHARS_PER_WORD) + 1 + -(-mutation // CHARS_PER_WORD)  # (Unit: <branch>) (Suite: ...) (Mutation: ...)
    return RULES.format(hook=HOOK, door=DOOR, kinds=KINDS, goal=goal, cap=cap, suite=suite, mutation=mutation, chars=CHARS_PER_WORD,
                        lines=lines, budget=cap - lines, names=names)


def lane_scope(worktree: Path, lane: str) -> list[str]:
    """The paths a lane may touch (`docs/modules/<lane>.md`, its **Scope:** line): each backticked path, and `tests/` when the
    line says tests. A path ending in `/` is a folder, any other a file. No lane document, no scope: no unit of it starts."""
    doc = worktree / "docs" / "modules" / f"{lane}.md"
    if not doc.is_file():
        raise DevloopError(f"lane {lane!r} has no docs/modules/{lane}.md, so its scope is not known and no unit of it starts")
    found = re.search(r"\*\*Scope:\*\*(.*?)(?:\n\s*\n|\n\*\*|\Z)", doc.read_text(), re.DOTALL)
    if found is None:
        raise DevloopError(f"docs/modules/{lane}.md has no **Scope:** line, so no unit of the lane starts")
    scope = re.findall(r"`([^`]+)`", found[1])
    return scope + (["tests/"] if re.search(r"\btests?\b", re.sub(r"`[^`]*`", "", found[1])) else [])


def outside(paths: list[str], scope: list[str]) -> list[str]:
    return [p for p in paths if not any(p == s or (s.endswith("/") and p.startswith(s)) for s in scope)]


def parse_report(message: str) -> dict[str, Any] | None:
    """The JSON report a worker ends with (the whole final message, in a code fence or not): its commit message, the checklist
    lines it covers and its mutation line, or None when it is not that."""
    try:
        found = records.parse_json(message)
    except ValueError:
        return None
    covers = found.get("covers") if isinstance(found, dict) else None
    ok = isinstance(covers, list) and covers and all(isinstance(c, str) for c in covers)
    if not (ok and isinstance(found.get("message"), str) and isinstance(found.get("mutation"), str)):
        return None
    return {"commit_message": found["message"], "covers": covers, "mutation": found["mutation"]}


async def ensure_worktree(root: Path, unit: str, name: str, goal: int) -> Path:
    """The unit's worktree, made on first use from the goal branch's tip (origin's main before a goal's first unit)."""
    path = root / proc.WORKTREES / name
    if path.exists():
        head = (await proc.git("symbolic-ref", "--short", "HEAD", cwd=path)).strip()
        if head != unit:
            raise DevloopError(f"{path} is on {head!r}, not on {unit!r}: not the unit's worktree")
        return path
    await proc.git("fetch", "--quiet", "origin", cwd=root)
    tips = (await proc.git("for-each-ref", "--format=%(refname:short)", f"refs/remotes/origin/goal/{goal}-*", cwd=root)).split()
    if len(tips) > 1:
        raise DevloopError(f"origin holds several branches for goal #{goal} ({', '.join(tips)}): the maintainer removes the others")
    made = await proc.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{unit}"], cwd=root, timeout=60.0)
    args = ["worktree", "add", "-q", str(path), unit] if made.code == 0 else ["worktree", "add", "-q", "-b", unit, str(path), *(tips or ["origin/main"])]
    await proc.git(*args, cwd=root)
    return path


async def restack(root: Path, path: Path, unit: str, goal: int, keep: Path, parent: Parent) -> None:
    """Put a unit the door refused for not applying onto the goal branch's tip again, its change on top (the door's own word for it:
    the worker restages against the goal branch). Such a unit was never pushed; a pushed one is amended by the door, which folds a fix
    into the unit's commit wherever it sits on the branch before the goal's PR opens, and into the goal's one commit after (ADR 0015 §1),
    so it is left alone. The change is carried as a patch in `keep` (a file in the worker's own folder, not git's stash, which every
    worktree and session shares); a conflict stays in the files as markers, for the worker to resolve, and a patch that cannot be applied
    at all stays in `keep` and is named."""
    if any(r["kind"] == records.VERDICT and r.get("pushed") for r in await log.history(parent, unit)):
        return
    await proc.git("fetch", "--quiet", "origin", cwd=root)
    tips = (await proc.git("for-each-ref", "--format=%(refname:short)", f"refs/remotes/origin/goal/{goal}-*", cwd=root)).split()
    if len(tips) != 1 or (await proc.run(["git", "merge-base", "--is-ancestor", tips[0], "HEAD"], cwd=path, timeout=60.0)).code == 0:
        return  # no goal branch yet, or the unit is already on its tip
    patch = ""
    if (await proc.git("status", "--porcelain", cwd=path)).strip():
        await proc.git("add", "--all", cwd=path)
        patch = await proc.git("diff", "--cached", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "HEAD", cwd=path)
        keep.write_text(patch)
    await proc.git("reset", "--hard", "-q", tips[0], cwd=path)
    if not patch:
        return
    applied = await proc.run(["git", "apply", "--3way", "--index", "--whitespace=nowarn", keep], cwd=path, timeout=120.0)
    if applied.code == 0:
        keep.unlink(missing_ok=True)
    elif not (await proc.git("diff", "--name-only", "--diff-filter=U", cwd=path)).strip():
        raise DevloopError(f"the change of {unit} does not apply on the goal branch's tip and no conflict was left to settle; it is kept in {keep}: {applied.err.strip()[-300:]}")


def prompt_for(unit: str, lane: str, goal: int, lines: list[str], findings: list[str], *, resumed: bool, root: Path, native: bool = False) -> str:
    """The task: the unit's lines and its work for a first call, the findings for a bounce, and for a resumed call told nothing new
    where to go on; every one states the commit rules (`commit_rules`, read from the checkout `root`) and how to report, the native
    worker's by what it has (`NATIVE_TESTS`, `NATIVE_REPORT`, `NATIVE_AGAIN`)."""
    bullets = "\n".join(f"- {f}" for f in findings)
    rules, again = commit_rules(root, goal), NATIVE_AGAIN if native else AGAIN
    if resumed:
        return BOUNCE.format(rules=rules, findings=bullets, again=again) if findings else CONTINUE.format(rules=rules, again=again)
    return FIRST.format(unit=unit, goal=goal, lane=lane, lines="\n".join(f"- {line}" for line in lines), rules=rules, report=NATIVE_REPORT if native else REPORT,
                        tests=NATIVE_TESTS if native else TESTS, findings=FINDINGS.format(findings=bullets) if findings else "")


def resets_at(reason: str) -> datetime | None:
    """When a usage limit lifts, from the wording of Claude Code's own message (`...limit reached|<epoch seconds>`), else None."""
    found = _RESETS.search(reason)
    return datetime.fromtimestamp(int(found[1]), timezone.utc) if found else None


@dataclass(frozen=True)
class Choice:
    """The harness a worker's bundle picked: Claude Code, or the native harness over the coder bundle `coder` (`bundle.<coder>.yaml`)."""

    coder: str | None = None

    @property
    def native(self) -> bool:
        return self.coder is not None

    def kept(self, name: str) -> str:
        """The file the unit `name`'s session is kept in. A session is the harness's own (a Claude Code id means nothing to a native store, and a
        store belongs to its coder bundle), so each choice keeps its own: a unit whose bundle changed its harness begins afresh in its worktree."""
        return f"{name}.session" if self.coder is None else f"{name}.{self.coder}.session"


CLAUDE_CODE = Choice()


def _bound(choice: Choice) -> Callable[..., Awaitable[dict[str, Any]]]:
    """`work` with `choice` set last, so no keyword of a call replaces it (as `loom.core.children` sets `parent`)."""
    @functools.wraps(work)
    async def handler(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return await work(*args, **{**kwargs, "choice": choice})

    return handler


class _Native:
    """`native.<coder>` as the end of a handler path (`loom_devloop.worker:native.<coder>`): `work` bound to the native harness over the
    coder bundle of that name, the way `loom.tools.mcp.McpServer` binds a server's tool by name. A name no bundle file can have is no attribute."""

    def __getattr__(self, coder: str) -> Callable[..., Awaitable[dict[str, Any]]]:
        if _CODER.fullmatch(coder) is None:
            raise AttributeError(coder)
        return _bound(Choice(coder))


native = _Native()


async def build_harness(choice: Choice, root: Path, parent: Parent, workspace: Path, name: str) -> Harness:
    """The harness `choice` names, not yet probed. A native one is refused here, before any call of a model, for what would only fail in
    the middle of the work: no OS sandbox for its test capability (`sandbox`), or a coder bundle that does not load. Its sessions' stores
    live in `workspace`, beside the kept session, under the unit's name."""
    if choice.coder is None:
        return ClaudeCodeHarness(model=MODEL, plugin_dir=root / proc.PLUGIN, events=(parent.api, parent.adapter))
    await sandbox.confine([], writable=[])  # (the check `run_tests` makes at its first call: answered now, before the work)
    file = root / BUNDLES / f"bundle.{choice.coder}.yaml"
    try:
        bundle = load_bundle(file)
    except Exception as exc:  # a file is a trust boundary: whatever it does, it is not a bundle
        raise DevloopError(f"the coder bundle {file} of the native worker does not load: {exc}"[:600]) from exc
    return NativeHarness(bundle, store=workspace / f"{name}.{choice.coder}")


async def work(
    unit: str, lane: str, goal: int, lines: list[str], worktree: str | None = None, findings: list[str] | None = None,
    *, workspace: Path, parent: Parent | None = None, choice: Choice = CLAUDE_CODE,
) -> dict[str, Any]:
    """Run `unit` in its worktree and report. `findings` makes the call a bounce; with a session kept and none given it
    continues it. The report is a `report` record (`records`): `reported` with a change inside the lane's scope and a final
    message that is the JSON report; `outside`, `failed` or `limit` otherwise, each with its reason. `parent` is whom this worker
    reports to, which the engine passes (`loom.tools.children`); a worker with none reports nothing and fails at its first claim.
    `choice` is the harness the bundle picked (`native`); a call that names none is Claude Code."""
    lane_of, number, _ = records.parse_unit(unit)
    name = records.worktree_of(unit)
    if (lane_of, number) != (lane, goal) or worktree not in (None, name):
        raise DevloopError(f"unit {unit!r} does not belong to lane {lane!r}, goal #{goal} and worktree {worktree!r}")
    findings = findings or []
    workspace = workspace.resolve()  # (the folder arrives relative to the checkout, and git runs in the worktree)
    memory = workspace / choice.kept(name)
    session = memory.read_text().strip() if memory.is_file() else None
    try:
        await report_to_parent([records.record(records.CLAIM, unit, records.WORKING, lane=lane, goal=goal, worktree=name, lines=lines,
                                               bounce=bool(findings) or session is not None, session=session)], parent=parent)
        assert parent is not None  # (the claim above refused without one)
        return await _work(unit, lane, goal, lines, name, findings, session, memory, workspace, parent, choice)
    except BaseException as exc:  # a unit is never left `working` by this handler, a stop (cancel) while the claim is sent included
        failed = records.record(records.REPORT, unit, records.FAILED, lane=lane, goal=goal, worktree=name, lines=lines, session=session,
                                paths=[], reason=f"the worker stopped unexpectedly: {type(exc).__name__}: {exc}"[:600])
        try:
            await report_to_parent([failed], parent=parent)
        except Exception:  # the parent cannot be told; the first error is the one raised
            pass
        raise


async def _work(
    unit: str, lane: str, goal: int, lines: list[str], name: str, findings: list[str], session: str | None, memory: Path, workspace: Path,
    parent: Parent, choice: Choice,
) -> dict[str, Any]:
    paths: list[str] = []
    session_now = session
    try:
        root = proc.checkout()
        path = await ensure_worktree(root, unit, name, goal)
        scope = lane_scope(path, lane)
        if session is not None or findings:
            await restack(root, path, unit, goal, workspace / f"{name}.restack.patch", parent)
        harness = await build_harness(choice, root, parent, workspace, name)
        await harness.probe()
        task = prompt_for(unit, lane, goal, lines, findings, resumed=session is not None, root=root, native=choice.native)
        result = await harness.run(HarnessRun(task=task, workspace=path, session=session))
        session_now = result.session
        memory.write_text(session_now)
        paths = [p for p in (await proc.git("diff", "--cached", "--name-only", "--no-renames", "-z", cwd=path)).split("\0") if p]
        more = _judge(result.message, paths, scope)
        usage = {"tokens": result.usage.tokens.model_dump(), "cost": result.usage.report.get("total_cost_usd")} if result.usage else None
        more |= {"usage": usage, "message": result.message[:2000]}
    except HarnessRunFailed as exc:
        session_now = exc.session or session
        limited = _LIMIT.search(str(exc))
        more = {"state": records.LIMIT if limited else records.FAILED, "reason": str(exc)[:600]}
        if limited and (until := resets_at(str(exc))):
            more["resets_at"] = until.isoformat()
            await report_to_parent([records.wait(unit, until)], parent=parent)
    except (HarnessUnavailable, DevloopError) as exc:
        more = {"state": records.FAILED, "reason": str(exc)[:600]}
    if session_now:
        memory.write_text(session_now)  # a failed session is kept too: the next call resumes it
    state = more.pop("state")
    report = records.record(records.REPORT, unit, state, lane=lane, goal=goal, worktree=name, lines=lines, session=session_now, paths=paths, **more)
    await report_to_parent([report], parent=parent)
    return {"unit": unit, "state": state, "session": session_now, "paths": len(paths)}


def _judge(message: str, paths: list[str], scope: list[str]) -> dict[str, Any]:
    """What the finished run came to: the state, the paths outside the lane's scope, and the commit message, covers and
    mutation when it is `reported`."""
    stray = outside(paths, scope)
    if stray:
        return {"state": records.OUTSIDE, "outside": stray, "reason": f"the change touches outside lane scope: {stray[:5]}"}
    if not paths:
        return {"state": records.FAILED, "outside": [], "reason": "the run staged no change"}
    parsed = parse_report(message)
    if parsed is None:
        return {"state": records.FAILED, "outside": [], "reason": "the final message is not the JSON report {message, covers, mutation}"}
    return {"state": records.REPORTED, "outside": [], **parsed}
