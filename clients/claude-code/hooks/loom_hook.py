#!/usr/bin/env python3
"""A Claude Code hook: send this session event to Loom as one observation (standard library, Python 3.9+).

stdin is Claude Code's event JSON. The record carries five things, each read from a named field and never
the whole event: its kind, the session id, the tool's name, a timestamp and an id. A tool use has an id of
its own from the source, so a resend names the same record (a push adapter refuses a random one, ADR 0001
§4). Nothing the source gives tells two Stops, two compactions or two resumes of a session apart, and none
may collapse into another, so those take the hook's clock into their id: each is a record, and a record sent
again is the same record. The prompt, a tool's input or output, a message and the environment are never
read. LOOM_URL names the Loom, LOOM_ADAPTER its `trigger: push` adapter, and LOOM_TOKEN is the bearer token
Loom issued this session's caller (`python -m loom.api.tokens`), sent with every record; with any of them unset
this does nothing. A hook never matters to the session: one wall-clock bound, then exit 0, whether Loom is down,
refuses or stalls.
"""
import json
import os
import sys
import threading
import urllib.request
from datetime import datetime, timezone

SECONDS = 1.2  # a SessionEnd hook is cut off at 1.5 s, whatever its own timeout says
# event: (kind, the field of the event that says what it is about)
EVENTS = {
    "SessionStart": ("session_start", "source"),
    "SessionEnd": ("session_end", "reason"),
    "PostToolUse": ("tool_use", "tool_use_id"),
    "PostToolUseFailure": ("tool_use", "tool_use_id"),
    "Stop": ("stop", "prompt_id"),
    "SubagentStop": ("subagent_stop", "agent_id"),
}


def text(value):
    return value if isinstance(value, str) else ""


def record(event):
    """The record for one event, or None when the event is no kind sent or names no session."""
    kind, unique = EVENTS.get(event.get("hook_event_name"), (None, None))
    session = text(event.get("session_id"))
    if kind is None or not session:
        return None
    now, about = datetime.now(timezone.utc), text(event.get(unique))
    parts = [session, kind, about]
    if kind != "tool_use" or not about:
        parts.append(now.strftime("%Y%m%dT%H%M%S%fZ"))
    out = {"id": ":".join(parts), "kind": kind, "session_id": session, "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if kind == "tool_use" and text(event.get("tool_name")):
        out["tool"] = event["tool_name"]
    return out


def main():
    base, adapter, token = os.environ.get("LOOM_URL"), os.environ.get("LOOM_ADAPTER"), os.environ.get("LOOM_TOKEN")
    if not base or not adapter or not token:
        return
    wall = threading.Timer(SECONDS, os._exit, (0,))  # the socket timeout bounds one wait, not a slow drip
    wall.daemon = True
    wall.start()
    try:
        item = record(json.loads(sys.stdin.buffer.read()))
        if item is not None:
            body = json.dumps({"adapter": adapter, "records": [item]}).encode()
            request = urllib.request.Request(
                base.rstrip("/") + "/observations", data=body,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=SECONDS).close()
    except Exception:  # Loom down, refusing or slow, or an event this cannot read: none may reach the session
        pass


if __name__ == "__main__":
    main()
