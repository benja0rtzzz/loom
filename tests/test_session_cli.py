"""The claude and codex transports in a kept session (`inference.session: keep`), over fake CLIs on disk.

Each fake keeps a folder of the sessions it knows and a log of every call (argv, stdin), and answers as the
real CLI was seen to: a resume of a session it does not know fails with its own words (claude: stderr, exit 1,
probed on 2.1.283; codex: the wording in the 0.163.0 binary's strings), a session id is the one the CLI names,
a hung call has already begun its session. A stateless call (no `session`) is unchanged: its argv is pinned.
Nothing here depends on what a killed child got to write: a timeout fires on the transport's own clock, so the id a
claude call keeps is the one the transport named, and what a killed codex run had printed is stood in for.
"""

from __future__ import annotations

import json
import os
import stat
import uuid
from pathlib import Path

import pytest

from loom.contracts import InferenceConfig
from loom.inference import ClaudeCliTransport, CodexCliTransport, Message, Role, SessionLost, SessionRef, TransportError
from loom.inference.codex import MIN_CODEX_SESSION_VERSION, MIN_CODEX_VERSION
from loom.inference.transport import build_transport
from loom.tools import CodexCliTimeout
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys, time, uuid
args = sys.argv[1:]
if "--version" in args:
    print("2.1.283 (Claude Code)"); sys.exit(0)
state, mode = os.environ["FAKE_STATE"], os.environ.get("FAKE_MODE", "ok")
flag = lambda name: args[args.index(name) + 1] if name in args else None
prompt = sys.stdin.read()
with open(os.path.join(state, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": args, "stdin": prompt}) + "\\n")
resume, begin = flag("--resume"), flag("--session-id")
if resume and not os.path.exists(os.path.join(state, resume)):
    sys.stderr.write("No conversation found with session ID: " + resume + "\\n"); sys.exit(1)
sid = resume or begin or str(uuid.uuid4())
if resume or begin:
    open(os.path.join(state, sid), "w").close()
if mode == "hang":
    time.sleep(60)
if mode == "garbage":
    print("not json at all"); sys.exit(0)
if mode == "compact":
    sid += "-compacted"; open(os.path.join(state, sid), "w").close()
body = {"type": "result", "is_error": mode == "is-error", "result": os.environ.get("FAKE_REPLY", "pong"),
        "session_id": sid, "usage": {"input_tokens": 3, "output_tokens": 2}}
if mode == "gone-body":
    body.update(is_error=True, result="No conversation found with session ID: " + (resume or ""))
print(json.dumps(body)); sys.exit(1 if body["is_error"] else 0)
"""

FAKE_CODEX = """#!/usr/bin/env python3
import json, os, sys, time, uuid
args = sys.argv[1:]
if "--version" in args:
    print("codex-cli " + os.environ.get("FAKE_VERSION", "0.163.0")); sys.exit(0)
state, mode = os.environ["FAKE_STATE"], os.environ.get("FAKE_MODE", "ok")
prompt = sys.stdin.read()
with open(os.path.join(state, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": args, "stdin": prompt}) + "\\n")
out = args[args.index("--output-last-message") + 1]
resume = args[args.index("resume") + 1] if "resume" in args else None
if resume and not os.path.exists(os.path.join(state, resume)):
    sys.stderr.write("Error: No saved session found with ID " + resume + "\\n"); sys.exit(1)
thread = resume or str(uuid.uuid4())
open(os.path.join(state, thread), "w").close()
if "--json" in args and mode != "no-thread":
    print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
if mode == "hang":
    time.sleep(60)
if mode == "turn-failed":
    print(json.dumps({"type": "turn.failed", "error": {"message": "model overloaded"}})); sys.exit(1)
if mode != "no-file":
    open(out, "w").write(os.environ.get("FAKE_REPLY", "pong") + "\\n")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}}))
"""

SYSTEM, ASK = Message(role=Role.system, content="BE-TERSE"), Message(role=Role.user, content="what now?")


class Cli:
    """A fake CLI's folder, and the transport that drives it."""

    def __init__(self, tmp_path: Path, script: str, make):
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.binary = tmp_path / "cli"
        self.binary.write_text(script)
        self.binary.chmod(self.binary.stat().st_mode | stat.S_IEXEC)
        self.make = make

    def transport(self, mode: str = "ok", *, version: str | None = None, **kwargs):
        env = {**os.environ, "FAKE_STATE": str(self.state), "FAKE_MODE": mode, **({"FAKE_VERSION": version} if version else {})}
        return self.make(binary=str(self.binary), env=env, **kwargs)

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in (self.state / "calls.jsonl").read_text().splitlines()]

    def flag(self, call: int, name: str) -> str:
        argv = self.calls()[call]["argv"]
        return argv[argv.index(name) + 1]


@pytest.fixture
def claude(tmp_path):
    return Cli(tmp_path, FAKE_CLAUDE, lambda **kw: ClaudeCliTransport(model="sonnet", **kw))


@pytest.fixture
def codex(tmp_path):
    return Cli(tmp_path, FAKE_CODEX, lambda **kw: CodexCliTransport(model="gpt-5", **kw))


# --- claude -----------------------------------------------------------------------------------------------------------------------


async def test_claude_stateless_is_unchanged(claude):
    done = await claude.transport().complete([SYSTEM, ASK])
    argv = claude.calls()[0]["argv"]
    assert "--no-session-persistence" in argv and "--resume" not in argv and "--session-id" not in argv
    assert done.session is None  # a stateless call names no session, though the CLI's reply carries one


async def test_claude_begins_a_session_of_its_own(claude):
    done = await claude.transport().complete([SYSTEM, ASK], session=SessionRef())
    argv = claude.calls()[0]["argv"]
    assert "--no-session-persistence" not in argv and "--resume" not in argv
    assert done.session == claude.flag(0, "--session-id")  # the id it gave is the one it reports


async def test_claude_resumes_the_given_session(claude):
    first = await claude.transport().complete([SYSTEM, ASK], session=SessionRef())
    done = await claude.transport().complete([SYSTEM, ASK], session=SessionRef(id=first.session))
    assert claude.flag(1, "--resume") == first.session and "--session-id" not in claude.calls()[1]["argv"]
    assert done.session == first.session


async def test_claude_names_what_the_cli_names(claude):
    first = await claude.transport("compact").complete([SYSTEM, ASK], session=SessionRef())
    assert first.session.endswith("-compacted")  # a compacted session may go by a new id: that one is resumed next
    await claude.transport().complete([SYSTEM, ASK], session=SessionRef(id=first.session))
    assert claude.flag(1, "--resume") == first.session


async def test_claude_lost_session(claude):
    with pytest.raises(SessionLost, match="is gone") as lost:
        await claude.transport().complete([SYSTEM, ASK], session=SessionRef(id="no-such-session"))
    assert lost.value.session == "no-such-session"


async def test_claude_lost_session_as_a_reply(claude):
    (claude.state / "known").touch()
    with pytest.raises(SessionLost) as lost:
        await claude.transport("gone-body").complete([SYSTEM, ASK], session=SessionRef(id="known"))
    assert lost.value.session == "known"


async def test_claude_lost_is_only_for_a_resume(claude):
    with pytest.raises(TransportError) as failed:
        await claude.transport("gone-body").complete([SYSTEM, ASK], session=SessionRef())
    assert not isinstance(failed.value, SessionLost)  # a new session cannot be lost


async def test_claude_timeout_keeps_a_resumed_id(claude):
    first = await claude.transport().complete([SYSTEM, ASK], session=SessionRef())
    with pytest.raises(TransportError, match="exceeded") as hung:
        await claude.transport("hang", timeout=0.6).complete([SYSTEM, ASK], session=SessionRef(id=first.session))
    assert hung.value.session == first.session and not isinstance(hung.value, SessionLost)


async def test_claude_timeout_keeps_a_new_id(claude, monkeypatch):
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=7))  # the id the transport names before the run, which may never start
    with pytest.raises(TransportError, match="exceeded") as hung:
        await claude.transport("hang", timeout=0.6).complete([SYSTEM, ASK], session=SessionRef())
    assert hung.value.session == str(uuid.UUID(int=7))


async def test_claude_stateless_timeout_names_none(claude):
    with pytest.raises(TransportError) as hung:
        await claude.transport("hang", timeout=0.6).complete([SYSTEM, ASK])
    assert hung.value.session is None


async def test_claude_malformed_output(claude):
    first = await claude.transport().complete([SYSTEM, ASK], session=SessionRef())
    with pytest.raises(TransportError, match="no parseable") as bad:
        await claude.transport("garbage").complete([SYSTEM, ASK], session=SessionRef(id=first.session))
    assert bad.value.session == first.session  # a resumed session is known to exist
    with pytest.raises(TransportError, match="no parseable") as fresh:
        await claude.transport("garbage").complete([SYSTEM, ASK], session=SessionRef())
    assert fresh.value.session is None  # a new one may never have been begun


async def test_claude_error_reply_names_session(claude):
    with pytest.raises(TransportError, match="pong") as failed:
        await claude.transport("is-error").complete([SYSTEM, ASK], session=SessionRef())
    assert failed.value.session == claude.flag(0, "--session-id")
    with pytest.raises(TransportError) as stateless:
        await claude.transport("is-error").complete([SYSTEM, ASK])
    assert stateless.value.session is None


async def test_claude_system_prompt_every_call(claude):
    first = await claude.transport().complete([SYSTEM, ASK], session=SessionRef())
    await claude.transport().complete([SYSTEM, ASK], session=SessionRef(id=first.session))
    assert [claude.flag(i, "--system-prompt") for i in (0, 1)] == ["BE-TERSE", "BE-TERSE"]  # it is not in the session


# --- codex ------------------------------------------------------------------------------------------------------------------------


async def test_codex_stateless_is_unchanged(codex):
    done = await codex.transport().complete([SYSTEM, ASK])
    argv = codex.calls()[0]["argv"]
    assert "--json" not in argv and "resume" not in argv and argv[-1] == "-"
    assert done.session is None and done.text == "pong"


async def test_codex_begins_a_thread(codex):
    done = await codex.transport().complete([SYSTEM, ASK], session=SessionRef())
    argv = codex.calls()[0]["argv"]
    assert "--json" in argv and "resume" not in argv
    assert "BE-TERSE" in codex.calls()[0]["stdin"] and done.session == next(p.name for p in codex.state.iterdir() if p.name != "calls.jsonl")


async def test_codex_resumes_with_new_turns(codex):
    first = await codex.transport().complete([SYSTEM, ASK], session=SessionRef())
    done = await codex.transport().complete([SYSTEM, Message(role=Role.user, content="and then?")], session=SessionRef(id=first.session))
    argv = codex.calls()[1]["argv"]
    assert argv[-3:] == ["resume", first.session, "-"]
    assert argv.index("--sandbox") < argv.index("resume")  # exec's own options, which `resume` does not take
    assert "BE-TERSE" not in codex.calls()[1]["stdin"] and "and then?" in codex.calls()[1]["stdin"]  # the thread holds the rest
    assert done.session == first.session


async def test_codex_lost_session(codex):
    with pytest.raises(SessionLost, match="is gone") as lost:
        await codex.transport().complete([SYSTEM, ASK], session=SessionRef(id="no-such-thread"))
    assert lost.value.session == "no-such-thread"


async def test_codex_timeout_keeps_its_thread(codex):
    first = await codex.transport().complete([SYSTEM, ASK], session=SessionRef())  # (a run that finished: the thread is its)
    with pytest.raises(TransportError, match="exceeded") as resumed:
        await codex.transport("hang", timeout=1.0).complete([SYSTEM, ASK], session=SessionRef(id=first.session))
    assert resumed.value.session == first.session  # a resume is known to exist, whatever the killed run got to print


async def killed_after(codex, monkeypatch, printed: str, session: SessionRef) -> TransportError:
    """The transport's reply to a run killed at its timeout that had printed `printed` by then."""
    async def killed(args, **kwargs):
        raise CodexCliTimeout("codex call exceeded 1s and was killed", stdout=printed)

    monkeypatch.setattr("loom.inference.codex.run_codex", killed)
    with pytest.raises(TransportError, match="exceeded") as hung:
        await codex.transport().complete([SYSTEM, ASK], session=session)
    return hung.value


async def test_codex_killed_run_names_its_thread(codex, monkeypatch):
    announced = json.dumps({"type": "thread.started", "thread_id": "t-new"}) + "\n"
    hung = await killed_after(codex, monkeypatch, "a log line\n" + announced, SessionRef())
    assert hung.session == "t-new"  # the thread it printed before it hung


async def test_codex_killed_run_may_name_none(codex, monkeypatch):
    assert (await killed_after(codex, monkeypatch, "", SessionRef())).session is None  # killed before it printed: nothing to keep
    assert (await killed_after(codex, monkeypatch, "", SessionRef(id="t-old"))).session == "t-old"  # a resume still stands


async def test_codex_failed_turn_keeps_its_thread(codex):
    with pytest.raises(TransportError, match="model overloaded") as failed:
        await codex.transport("turn-failed").complete([SYSTEM, ASK], session=SessionRef())
    thread = next(p.name for p in codex.state.iterdir() if p.name != "calls.jsonl")
    assert failed.value.session == thread and not isinstance(failed.value, SessionLost)


async def test_codex_names_no_unannounced_thread(codex):
    done = await codex.transport("no-thread").complete([SYSTEM, ASK], session=SessionRef())
    assert done.text == "pong" and done.session is None  # the reply stands; there is no session to keep


async def test_codex_malformed_output(codex):
    with pytest.raises(TransportError, match="wrote no last message"):
        await codex.transport("no-file").complete([SYSTEM, ASK], session=SessionRef())


async def test_codex_keep_wants_the_resume_cli(codex):
    old = "0.150.0"
    assert (0, 150, 0) >= MIN_CODEX_VERSION and (0, 150, 0) < MIN_CODEX_SESSION_VERSION
    await codex.transport(version=old).probe()  # fine for a stateless call
    with pytest.raises(TransportError, match=r"0\.150\.0 found, 0\.163\.0\+ required for inference\.session 'keep'"):
        await codex.transport(version=old, for_session=True).probe()
    await codex.transport(version="0.163.0", for_session=True).probe()


async def test_codex_stateless_probe_is_plain(codex):
    with pytest.raises(TransportError) as refused:
        await codex.transport(version="0.100.0").probe()
    assert "inference.session" not in str(refused.value)  # (the plain floor, as it was)


@pytest.mark.parametrize("session, wanted", [("keep", True), ("fresh", False)])
def test_codex_keep_builds_a_probing_one(session, wanted):
    config = InferenceConfig(provider="codex-cli", model="m", location="remote", session=session)
    assert build_transport(config).for_session is wanted
