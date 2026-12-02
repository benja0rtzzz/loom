"""The plugin's hook (`clients/claude-code/hooks/loom_hook.py`). Fed events that carry secrets, prompts and paths, it must store
a record of five fields in a real `python -m loom.api` (`tests/claude_code_support.py`); whatever Loom does (down, refusing,
stalling, behind a proxy variable), it must print nothing and exit 0 inside its bound; without LOOM_URL and LOOM_ADAPTER it must
not even connect; and no two events of a session may collapse into one record. What it records and sends is asked of its `main()`
called in this process (`run_hook_here`); what only a process shows (the same record from the command `hooks.json` declares, run
the way Claude Code runs it: through a shell, the event JSON on stdin, under the `python3` Claude Code would find, not this venv's;
four at once; a stall; a huge input) is launched.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from .children_support import free_port
from .claude_code_support import (  # noqa: F401  (the fixtures)
    ADAPTER, ANY_TOKEN, bare, dead_proxy_env, event, loom, needs_system_python, run_hook, run_hook_here, sink,
)

from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)

pytestmark = needs_system_python

KEY, PASSWORD, ENV_KEY = "sk-live-9f8e7d6c", "correct-horse-battery", "sk-ant-env-secret-1"
LEAKS = (KEY, PASSWORD, ENV_KEY, "private-project", "/Users/dev", "curl", "Bearer")
# case: (event builder, the record's kind, what the source says it is about, the tool named or None)
CASES = {
    "bash": (lambda s: event(
        "PostToolUse", s, tool_name="Bash", tool_use_id="toolu_01", duration_ms=12,
        prompt=f"please use {PASSWORD}",  # a prompt, as an event can carry one
        tool_input={"command": f"curl -H 'Authorization: Bearer {KEY}' https://api.example.com", "timeout": 120000},
        tool_response={"stdout": f"ok {KEY}", "stderr": ""},
    ), "tool_use", "toolu_01", "Bash"),
    "agent": (lambda s: event(
        "PostToolUse", s, tool_name="Agent", tool_use_id="toolu_02",
        tool_input={"prompt": f"my password is {PASSWORD}", "subagent_type": "Explore", "description": "look"},
        tool_response={"content": [{"type": "text", "text": PASSWORD}]},
    ), "tool_use", "toolu_02", "Agent"),
    "failed": (lambda s: event(
        "PostToolUseFailure", s, tool_name="Write", tool_use_id="toolu_03", error=f"denied {KEY}",
        tool_input={"file_path": "/Users/dev/.env", "content": f"KEY={KEY}"}, is_interrupt=False,
    ), "tool_use", "toolu_03", "Write"),
    "stop": (lambda s: event(
        "Stop", s, prompt_id="prompt-7", stop_hook_active=False, last_assistant_message=f"the key is {KEY}",
        background_tasks=[{"id": "t1", "type": "shell", "command": f"echo {KEY}"}],
    ), "stop", "prompt-7", None),
    "subagent": (lambda s: event(
        "SubagentStop", s, agent_id="agent-9", agent_type="Explore", last_assistant_message=PASSWORD,
        agent_transcript_path="/Users/dev/.claude/projects/p/subagents/agent-9.jsonl",
    ), "subagent_stop", "agent-9", None),
    "start": (lambda s: event(
        "SessionStart", s, source="startup", model="claude-opus-5", session_title=f"about {PASSWORD}",
    ), "session_start", "startup", None),
    "end": (lambda s: event("SessionEnd", s, reason="other"), "session_end", "other", None),
}
# events the source gives nothing per-occurrence for: a Stop without a prompt id, a Stop again for one prompt, a
# second compaction, a second resume
REPEATS = {
    "stop_no_prompt": lambda s: event("Stop", s, stop_hook_active=False),
    "stop_again": lambda s: event("Stop", s, prompt_id="prompt-7", stop_hook_active=True),
    "compaction": lambda s: event("SessionStart", s, source="compact", model="claude-opus-5"),
    "resume": lambda s: event("SessionStart", s, source="resume", seconds_since_last_response=5400),
}


def at(loom, session):
    return loom.rows(f"fields.session_id == '{session}'")


@pytest.mark.parametrize("case", CASES)
def test_a_record_holds_only_the_event(loom, case):
    build, kind, about, tool = CASES[case]
    session = f"leak-{case}"

    done = run_hook_here(build(session), LOOM_TOKEN=loom.token, LOOM_URL=loom.base, LOOM_ADAPTER=ADAPTER, ANTHROPIC_API_KEY=ENV_KEY)

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")  # a SessionStart hook's stdout reaches the model
    [row] = at(loom, session)
    fields = row["fields"]
    assert {k: v for k, v in fields.items() if k not in ("id", "at")} == {
        "kind": kind, "session_id": session, **({"tool": tool} if tool else {})}
    stem = f"{session}:{kind}:{about}"
    # a tool use has an id of its own, so it is stored once; any other event adds the hook's clock to be its own
    assert re.fullmatch(re.escape(stem) if tool else re.escape(stem) + r":\d{8}T\d{12}Z", fields["id"])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", fields["at"]) and row["timestamp"] == fields["at"]
    assert [leak for leak in LEAKS if leak in repr(row)] == []


def test_the_declared_command_records(loom):
    build, kind, about, tool = CASES["bash"]

    done = run_hook(build("launched"), LOOM_TOKEN=loom.token, LOOM_URL=loom.base, LOOM_ADAPTER=ADAPTER, ANTHROPIC_API_KEY=ENV_KEY)

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    [row] = at(loom, "launched")
    assert row["fields"]["id"] == f"launched:{kind}:{about}" and row["fields"]["tool"] == tool
    assert [leak for leak in LEAKS if leak in repr(row)] == []


def test_a_resend_changes_nothing(loom):
    item = event("PostToolUse", "resend", tool_name="Bash", tool_use_id="toolu_r1", tool_input={"command": "ls"})
    env = {"LOOM_TOKEN": loom.token, "LOOM_URL": loom.base, "LOOM_ADAPTER": ADAPTER}
    run_hook_here(item, **env)
    [first] = at(loom, "resend")

    time.sleep(1.1)  # the resend carries a later timestamp; the row Loom holds stays the first
    assert run_hook_here(item, **env).returncode == 0

    assert at(loom, "resend") == [first]
    run_hook_here({**item, "tool_use_id": "toolu_r2"}, **env)  # another tool use is another record
    assert len(at(loom, "resend")) == 2


@pytest.mark.parametrize("case", REPEATS)
def test_distinct_events_never_collapse(loom, case):
    session, env = f"repeat-{case}", {"LOOM_TOKEN": loom.token, "LOOM_URL": loom.base, "LOOM_ADAPTER": ADAPTER}
    item = REPEATS[case](session)

    assert [run_hook_here(item, **env).returncode for _ in range(2)] == [0, 0]  # the same payload twice is two events

    rows = at(loom, session)
    assert len({row["fields"]["id"] for row in rows}) == len(rows) == 2
    sent = loom.client.post(f"{loom.base}/observations", json={"adapter": ADAPTER, "records": [rows[0]["fields"]]})
    assert [o["status"] for o in sent.json()["records"]] == ["stored"] and at(loom, session) == rows  # a record again: a no-op


def test_two_hooks_at_once_both_land(loom):
    def fire(n):
        item = event("PostToolUse", "parallel", tool_name="Read", tool_use_id=f"toolu_p{n}")
        return run_hook(item, LOOM_TOKEN=loom.token, LOOM_URL=loom.base, LOOM_ADAPTER=ADAPTER)

    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(fire, range(4)))

    assert [(d.returncode, d.stdout, d.stderr) for d in done] == [(0, "", "")] * 4
    assert sorted(r["fields"]["id"] for r in at(loom, "parallel")) == sorted(f"parallel:tool_use:toolu_p{n}" for n in range(4))


def test_a_422_from_loom_is_ignored(loom):
    item = event("PostToolUse", "refused", tool_name="Bash", tool_use_id="toolu_x1")

    done = run_hook_here(item, LOOM_TOKEN=loom.token, LOOM_URL=loom.base, LOOM_ADAPTER="no-such-adapter")  # Loom: 422, no adapter by that name

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert at(loom, "refused") == []


def test_a_503_from_loom_is_ignored(bare):
    done = run_hook_here(event("Stop", "unready", prompt_id="p"), LOOM_TOKEN=bare.token, LOOM_URL=bare.base, LOOM_ADAPTER=ADAPTER)

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_loom_down_costs_the_session_nothing():
    started = time.monotonic()

    done = run_hook_here(event("SessionEnd", "down", reason="other"), LOOM_TOKEN=ANY_TOKEN, LOOM_URL=f"http://127.0.0.1:{free_port()}", LOOM_ADAPTER=ADAPTER)

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "") and time.monotonic() - started < 3


@pytest.mark.parametrize("name", ["Stop", "SessionEnd"])
def test_a_stalled_loom_is_cut_off(name):
    # One byte every 0.3 s never trips a socket timeout: only a bound on the whole hook ends this in time.
    with sink(drip=True) as stalled:
        started = time.monotonic()
        done = run_hook(event(name, "stalled", prompt_id="p", reason="other"), LOOM_TOKEN=ANY_TOKEN, LOOM_URL=stalled.url, LOOM_ADAPTER=ADAPTER, timeout=8)

    assert stalled.connections == 1 and (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert time.monotonic() - started < 2.5  # a SessionEnd hook is cut off by Claude Code at 1.5 s; the hook's own is under it


def test_a_proxy_is_not_asked(loom):
    item = event("PostToolUse", "proxied", tool_name="Bash", tool_use_id="toolu_y1")

    done = run_hook_here(item, LOOM_TOKEN=loom.token, LOOM_URL=loom.base, LOOM_ADAPTER=ADAPTER, **dead_proxy_env())  # Loom's address is explicit

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert len(at(loom, "proxied")) == 1


@pytest.mark.parametrize(
    ("url", "adapter", "connects"),
    [(True, True, 1), (True, False, 0), (False, True, 0), (False, False, 0)],
    ids=["both", "no_adapter", "no_url", "neither"],
)
def test_without_loom_it_does_nothing(url, adapter, connects):
    with sink() as quiet:
        env = {**({"LOOM_TOKEN": ANY_TOKEN, "LOOM_URL": quiet.url} if url else {}), **({"LOOM_ADAPTER": ADAPTER} if adapter else {})}

        done = run_hook_here(event("PostToolUse", "alone", tool_name="Bash", tool_use_id="toolu_a1"), **env)
        time.sleep(0.3)  # a connection made would be counted by now

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "") and quiet.connections == connects


def test_a_huge_input_is_never_sent():
    huge = "A" * 4_000_000
    item = event("PostToolUse", "huge", tool_name="Bash", tool_use_id="toolu_h1", tool_input={"command": huge},
                 tool_response={"stdout": huge})
    with sink() as loom_like:
        done = run_hook(item, LOOM_TOKEN=ANY_TOKEN, LOOM_URL=loom_like.url, LOOM_ADAPTER=ADAPTER)

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    [body] = loom_like.bodies
    assert len(body) < 500 and b"AAAA" not in body


@pytest.mark.parametrize(
    "item",
    [
        event("UserPromptSubmit", "other", prompt=f"my password is {PASSWORD}"),
        event("PreToolUse", "other", tool_name="Bash", tool_use_id="toolu_o1"),
        {"hook_event_name": "Stop", "prompt_id": "p"},
        "not json at all",
        "",
    ],
    ids=["prompt_event", "pre_tool_use", "no_session", "garbage", "empty"],
)
def test_what_it_cannot_name_is_not_sent(item):
    with sink() as loom_like:
        done = run_hook_here(item, LOOM_TOKEN=ANY_TOKEN, LOOM_URL=loom_like.url, LOOM_ADAPTER=ADAPTER)
        time.sleep(0.3)

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "") and loom_like.connections == 0
