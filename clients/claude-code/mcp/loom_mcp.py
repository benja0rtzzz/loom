#!/usr/bin/env python3
"""Loom's Agent API as MCP tools: JSON-RPC 2.0 over stdio, standard library only (Python 3.9+).

A thin translation, one tool per call the API exposes (src/loom/api/): a call's arguments become the
path, the query or the JSON body, and Loom's answer, or its refusal with the status it gave, comes back
as text. It adds no logic. It has no approve or reject tool and never will: a headless worker session
must not release the human-gated proposals of the parent that spawned it (ADR 0008 §4, human floors).
Loom's address is the environment's LOOM_URL, never a file of this plugin. Every call signs in with the
environment's LOOM_TOKEN, a token Loom issued this session's caller (`python -m loom.api.tokens`): Loom acts on
the caller it names, so a call with no token, or one Loom revoked, is refused.
"""
import http.client
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
READ_SECONDS, WRITE_SECONDS = 30, 900  # a cycle, or an add that extracts, waits on a model
TEXT = {"type": "string"}
LIMIT = {"limit": {"type": "integer"}}
PAGE = {"cursor": {"type": "string", "description": "the next_cursor of the page before"}, **LIMIT}
# name: (method, path, description, properties, required)
TOOLS = {
    "loom_health": ("GET", "/health", "Whether Loom is up, and why its store is not ready when it is not.", {}, ()),
    "loom_info": ("GET", "/info", "The agent's name, revision, uptime, and its adapters with their transports.", {}, ()),
    "loom_status": ("GET", "/status", "Each objective's stored status and the agent's liveness.", {}, ()),
    "loom_definition": ("GET", "/definition", "The bundle's shape: goal, adapters, capabilities, measures.", {}, ()),
    "loom_reports": ("GET", "/reports", "Every declared measure's live value (no_data is not zero).", {}, ()),
    "loom_report": ("GET", "/reports/{name}", "One measure's live value, by name.", {"name": TEXT}, ("name",)),
    "loom_signals": (
        "GET", "/signals", "Signals addressed to one reader, with whether each was acked.",
        {"to": TEXT, "kind": TEXT, "correlation_id": TEXT, "acked": {"type": "boolean"}, **LIMIT}, ("to",)),
    "loom_notifications": (
        "GET", "/notifications", "Notifications fired since the id given as `after`, in id order; suppressed ones are flagged.",
        {"after": {"type": "integer", "description": "the last id seen; 0 reads from the start"}, **LIMIT}, ()),
    "loom_cycles": ("GET", "/cycles", "Recent cycles, newest first.", PAGE, ()),
    "loom_cycle": ("GET", "/cycles/{cycle_id}", "One cycle in detail, by its id.", {"cycle_id": TEXT}, ("cycle_id",)),
    "loom_observations": (
        "GET", "/observations", "Read the observation log: fields chosen, a CEL filter, a time window.",
        {"select": {"type": "array", "items": TEXT, "description": "envelope columns or fields.<path>"},
         "filter": {**TEXT, "description": "a CEL predicate over the row"},
         "start": {**TEXT, "description": "ISO 8601 time, with a zone"}, "end": TEXT, **PAGE}, ("select",)),
    "loom_proposals": ("GET", "/proposals", "Proposals the gate parked for a human (read only: nothing here releases one).", {}, ()),
    "loom_run_cycle": (
        "POST", "/cycles", "Run a cycle now. A resent key returns the first result; a new key while one runs is a 409.",
        {"key": {**TEXT, "description": "names this command"}}, ("key",)),
    "loom_add_observations": (
        "POST", "/observations", "Hand records to a `trigger: push` adapter; each is stored or refused with a reason.",
        {"adapter": TEXT, "records": {"type": "array", "items": {}}}, ("adapter", "records")),
    "loom_open_conversation": (
        "POST", "/conversations", "Open a conversation with the agent. It holds no turn until its first one.",
        {"channel": {**TEXT, "description": "a chat agent's declared channel"},
         "customer": {**TEXT, "description": "the customer on that channel (a chat agent needs both)"}}, ()),
    "loom_take_turn": (
        "POST", "/conversations/{conversation_id}/turns", "Say one thing to the agent in a conversation and get its reply. Give `text`, or `choice` (an option the agent offered), not both.",
        {"conversation_id": TEXT, "text": TEXT, "choice": {**TEXT, "description": "the id of an option the agent offered earlier"},
         "refresh": {"type": "boolean", "description": "start the turn's model thread afresh"},
         "channel": TEXT, "customer": TEXT},
        ("conversation_id",)),
    "loom_read_turns": (
        "GET", "/conversations/{conversation_id}/turns", "The turns of a conversation, oldest first, a page at a time.",
        {"conversation_id": TEXT, "after": {"type": "integer", "description": "the next_after of the page before"}, **LIMIT},
        ("conversation_id",)),
}


def listing():
    return [
        {"name": name, "description": about, "annotations": {"readOnlyHint": method == "GET"},
         "inputSchema": {"type": "object", "properties": props, "required": list(need)}}
        for name, (method, _, about, props, need) in TOOLS.items()
    ]


def call(name, arguments):
    """(is_error, text) for one tool call: Loom's body on success, `HTTP <status>: <body>` on a refusal."""
    base = os.environ.get("LOOM_URL", "").rstrip("/")
    token = os.environ.get("LOOM_TOKEN", "")
    if not base or not token:
        return True, (
            "LOOM_URL and LOOM_TOKEN must both be set: LOOM_URL to the address of a running `python -m loom.api`, and "
            "LOOM_TOKEN to a token it issued (`python -m loom.api.tokens issue <bundle.yaml> <caller-id>`), then restart the session"
        )
    method, path = TOOLS[name][:2]
    args = dict(arguments)
    for key in re.findall(r"\{(\w+)\}", path):
        if key not in args:
            return True, f"missing argument: {key}"
        path = path.replace("{%s}" % key, urllib.parse.quote(str(args.pop(key)), safe=""))
    url, body = base + path, None
    if method == "GET":
        url += ("?" + urllib.parse.urlencode(args, doseq=True)) if args else ""
    else:
        body = json.dumps(args).encode()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # Loom's address is explicit, never a proxy's
    try:
        with opener.open(request, timeout=READ_SECONDS if method == "GET" else WRITE_SECONDS) as reply:
            return False, reply.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return True, f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')}"
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return True, f"cannot reach Loom at {base}: {exc}"


def handle(message):
    """The reply to one message, or None for a notification (JSON-RPC 2.0 answers none, whatever it says)."""
    if not isinstance(message, dict):
        return fail(None, -32600, "invalid request")
    if "id" not in message or "method" not in message:
        return None
    ident, method, params = message["id"], message["method"], message.get("params", {})
    if not isinstance(params, dict):
        return fail(ident, -32602, "params must be an object")
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "loom", "version": "0.1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": listing()}
    elif method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments", {})
        if name not in TOOLS:
            return fail(ident, -32602, f"unknown tool: {name}")
        if not isinstance(arguments, dict):
            return fail(ident, -32602, "arguments must be an object")
        is_error, text = call(name, arguments)
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return fail(ident, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def fail(ident, code, message):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def main():
    out = threading.Lock()

    def send(reply):
        with out:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()

    def serve(message):
        try:
            reply = handle(message)
        except Exception as exc:  # a tool must never take the server down
            named = isinstance(message, dict) and "id" in message  # a notification gets no reply, not even an error
            reply = fail(message["id"], -32603, f"internal error: {exc}") if named else None
        if reply is not None:
            send(reply)

    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            message = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):  # bad JSON, bytes that are no UTF-8 and a bottomless one are parse errors
            send(fail(None, -32700, "parse error"))
            continue
        if isinstance(message, dict) and message.get("method") == "tools/call":
            threading.Thread(target=serve, args=(message,)).start()  # a long cycle must not hold up a ping
        else:
            serve(message)


if __name__ == "__main__":
    main()
