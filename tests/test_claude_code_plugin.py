"""Loom's Claude Code plugin (`clients/claude-code/`) as a plugin: the layout the installed `claude` validates
(strictly) and loads with `--plugin-dir` (both skip with a reason when the CLI is absent), the pieces its
manifest names, the skills as pointers into the repo, and what holds of every file of it: standard library
only, Python 3.9 syntax, Loom's address nowhere. The MCP server and the hook run against a real Loom in
`test_claude_code_mcp.py` and `test_claude_code_hook.py`.
"""

from __future__ import annotations

import ast
import json
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from loom.contracts import AdapterConfig

from .claude_code_support import PLUGIN, ROOT, documented_adapter, needs_system_python, plugin_env

CLAUDE = shutil.which("claude")
SCRIPTS = [PLUGIN / "mcp" / "loom_mcp.py", PLUGIN / "hooks" / "loom_hook.py"]
EVENTS = {"SessionStart", "SessionEnd", "PostToolUse", "PostToolUseFailure", "Stop", "SubagentStop"}


def validate(path):
    """`claude plugin validate --strict --json` over `path`: a warning is a failure, the report is JSON."""
    return subprocess.run(
        [CLAUDE, "plugin", "validate", "--strict", "--json", str(path)], capture_output=True, text=True, timeout=90
    )


@pytest.mark.skipif(CLAUDE is None, reason="the claude CLI is not installed, so there is nothing to validate with")
def test_claude_validates_the_plugin():
    done = validate(PLUGIN)

    assert done.returncode == 0, done.stdout + done.stderr
    report = json.loads(done.stdout)
    assert report["success"] and report["strict"]
    parts = [report["manifest"], *report["contents"]]
    assert [p for p in parts if p["errors"] or p["warnings"]] == []


@pytest.mark.skipif(CLAUDE is None, reason="the claude CLI is not installed, so there is nothing to validate with")
def test_validate_bites_on_a_broken_hooks(tmp_path):
    # Without this the test above could pass for a validator that checks nothing it was handed.
    copy = tmp_path / "plugin"
    shutil.copytree(PLUGIN, copy, ignore=shutil.ignore_patterns("__pycache__"))
    (copy / "hooks" / "hooks.json").write_text('{"hooks": {"NoSuchEvent": [{"hooks": []}], "Stop": "x"}}')

    done = validate(copy)

    assert done.returncode != 0 and "NoSuchEvent" in done.stdout


@pytest.mark.skipif(CLAUDE is None, reason="the claude CLI is not installed, so nothing loads the plugin")
def test_claude_loads_it_from_plugin_dir():
    done = subprocess.run(
        [CLAUDE, "--plugin-dir", str(PLUGIN), "plugin", "details", "loom"],
        capture_output=True, text=True, timeout=90, cwd=ROOT,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert re.search(r"Skills \(2\)\s+loom-state, loom-unit", done.stdout)
    assert re.search(r"Hooks \(6\)\s+SessionStart, SessionEnd, PostToolUse, PostToolUseFailure, Stop, SubagentStop", done.stdout)
    assert re.search(r"MCP servers \(1\)\s+loom\b", done.stdout)


def test_the_manifest_names_what_exists():
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    server = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]["loom"]
    declared = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]

    assert manifest["name"] == "loom"
    assert server["env"] == {"LOOM_URL": "${LOOM_URL:-}", "LOOM_TOKEN": "${LOOM_TOKEN:-}"}  # the address and the token are the session's, passed on by name
    [script] = server["args"]
    assert (PLUGIN / script.removeprefix("${CLAUDE_PLUGIN_ROOT}/")).is_file()
    assert set(declared) == EVENTS
    for event, groups in declared.items():
        [handler] = [h for group in groups for h in group["hooks"]]
        assert handler["type"] == "command" and "hooks/loom_hook.py" in handler["command"], event
    assert (PLUGIN / "hooks" / "loom_hook.py").is_file()
    skills = sorted(p.parent.name for p in (PLUGIN / "skills").glob("*/SKILL.md"))
    assert skills == ["loom-state", "loom-unit"]
    for name in skills:
        assert re.search(rf"^name: {name}$", (PLUGIN / "skills" / name / "SKILL.md").read_text(), re.M)


def test_the_skills_are_pointers():
    tools = runpy.run_path(str(SCRIPTS[0]))["TOOLS"]
    for skill in (PLUGIN / "skills").glob("*/SKILL.md"):
        text = skill.read_text()
        assert len(text.splitlines()) <= 12, f"{skill.parent.name} is a second copy of what it points at"
        for path in re.findall(r"`((?:docs/|clients/|DESIGN\.md)[^`<]*)`", text):
            assert (ROOT / path).exists(), f"{skill.parent.name} points at {path}"
        assert set(re.findall(r"`(loom_\w+)`", text)) <= set(tools), f"{skill.parent.name} names a tool that is gone"


def test_the_unit_skill_names_a_real_step():
    unit = (PLUGIN / "skills" / "loom-unit" / "SKILL.md").read_text()
    routine = (ROOT / "docs" / "protocols" / "module-routine.md").read_text()
    [(number, heading)] = re.findall(r"step (\d+) \(([^)]+)\)", unit)

    assert "docs/protocols/module-routine.md" in unit and "Never commit or push" in unit
    assert re.search(rf"^## {heading}$", routine, re.M)  # the section the skill names
    assert re.search(rf"^{number}\. \*\*Coder", routine, re.M)  # and the step in it: the coder's, the one that codes
    assert "gh issue view" in unit and "docs/modules/<lane>.md" in unit and not re.search(r"pytest|worktree|scope", unit)


def test_the_readme_adapter_fits_the_hook():
    adapter = AdapterConfig.model_validate(documented_adapter())  # the loader's own reading of the README's yaml
    sent = runpy.run_path(str(SCRIPTS[1]))["record"](
        {"hook_event_name": "PostToolUse", "session_id": "s", "tool_use_id": "t", "tool_name": "Bash"})

    assert adapter.trigger.mode.value == "push"
    assert adapter.normalize.identity.strategy.value == "natural_key" and adapter.normalize.identity.key == ["$.id"]
    assert adapter.ingest.on_conflict.value == "ignore" and adapter.normalize.timestamp_from == "$.at"
    read = {path.removeprefix("$.") for path in [*adapter.normalize.identity.key, adapter.normalize.timestamp_from]}
    assert read <= set(sent) == {"id", "kind", "session_id", "at", "tool"}  # what the adapter reads, the hook sends


def test_hook_timing_is_pinned():
    declared = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    bound = runpy.run_path(str(SCRIPTS[1]))["SECONDS"]

    # A SessionEnd hook is cut off at 1.5 s, and a plugin hook's own timeout does not raise that budget.
    assert 0 < bound <= 1.3
    for name, [group] in declared.items():
        [handler] = group["hooks"]
        if name in ("PostToolUse", "PostToolUseFailure"):
            assert handler.get("async") is True and "timeout" not in handler, name  # a tool use never waits for Loom
        else:
            assert not handler.get("async") and handler["timeout"] == 5 > bound, name


@needs_system_python
def test_scripts_run_on_the_system_python():
    where = subprocess.run(
        ["python3", "-c", "import sys; print(sys.prefix, sys.version_info[:2] >= (3, 9))"],
        env=plugin_env(), capture_output=True, text=True, timeout=30,
    ).stdout.split()

    assert Path(where[0]).resolve() != Path(sys.prefix).resolve() and where[1] == "True"


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.stem)
def test_a_script_is_standard_library_only(script):
    tree = ast.parse(script.read_text(), feature_version=(3, 9))  # the python3 a session finds may be old
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}

    assert imported <= set(sys.stdlib_module_names)


def test_no_file_holds_loom_s_address():
    files = [p for p in PLUGIN.rglob("*") if p.is_file() and "__pycache__" not in p.parts]

    assert files and [p for p in files if re.search(r"://|127\.0\.0\.1|localhost", p.read_text())] == []
