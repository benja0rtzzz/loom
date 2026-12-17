"""The plugin's MCP server (`clients/claude-code/mcp/loom_mcp.py`) against a real `python -m loom.api` on a loopback port
(`tests/claude_code_support.py`). What only a process shows (the handshake over pipes, a message that is no JSON, a long call and
a ping, an unreachable Loom) is spoken to in JSON-RPC as `.mcp.json` starts it, under the `python3` Claude Code
would find, not this venv's; what a tool answers is asked of the server's own `handle`, called in this process. Every read is
compared with what Loom itself serves over HTTP, so a tool that answered from anywhere else would fail;
Loom's refusals must come back as Loom gave them. The tool table against Loom's own routes is
`test_claude_code_api.py`.
"""

from __future__ import annotations

import json
import runpy
import time
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from .children_support import free_port
from .claude_code_support import (  # noqa: F401  (the fixtures)
    ADAPTER, ANY_TOKEN, PLUGIN, bare, dead_proxy_env, loom, mcp_here, mcp_session, needs_system_python, sink,
)

from .one_certificate import one_certificate  # noqa: F401  (a fixture)

pytestmark = needs_system_python

# tool: (required, {property: type}); the tools that write are the two with a readOnlyHint of false
SCHEMAS = {
    "loom_health": ((), {}),
    "loom_info": ((), {}),
    "loom_status": ((), {}),
    "loom_definition": ((), {}),
    "loom_reports": ((), {}),
    "loom_report": (("name",), {"name": "string"}),
    "loom_signals": (
        ("to",), {"to": "string", "kind": "string", "correlation_id": "string", "acked": "boolean", "limit": "integer"}),
    "loom_notifications": ((), {"after": "integer", "limit": "integer"}),
    "loom_cycles": ((), {"cursor": "string", "limit": "integer"}),
    "loom_cycle": (("cycle_id",), {"cycle_id": "string"}),
    "loom_observations": (
        ("select",),
        {"select": "array", "filter": "string", "start": "string", "end": "string", "cursor": "string", "limit": "integer"}),
    "loom_proposals": ((), {}),
    "loom_run_cycle": (("key",), {"key": "string"}),
    "loom_add_observations": (("adapter", "records"), {"adapter": "string", "records": "array"}),
    "loom_open_conversation": ((), {"channel": "string", "customer": "string"}),
    "loom_take_turn": (
        ("conversation_id",),
        {"conversation_id": "string", "text": "string", "choice": "string", "refresh": "boolean", "channel": "string", "customer": "string"}),
    "loom_read_turns": (("conversation_id",), {"conversation_id": "string", "after": "integer", "limit": "integer"}),
}
WRITES = {"loom_run_cycle", "loom_add_observations", "loom_open_conversation", "loom_take_turn"}
RECORD = {"id": "mcp-1", "kind": "tool_use", "session_id": "mcp-sess", "at": "2026-10-17T10:00:00Z"}
ODD = "a+b&c#d/e f=g%h?i"  # every character a URL gives a meaning to


@pytest.fixture
def mcp(loom):
    with mcp_here(LOOM_TOKEN=loom.token, LOOM_URL=loom.base) as client:
        yield client


@pytest.fixture
def launched(loom):
    with mcp_session(LOOM_TOKEN=loom.token, LOOM_URL=loom.base) as client:
        yield client


def no_clock(report):
    return {k: v for k, v in report.items() if k != "computed_at"}


def steady(path, body):
    """`body` without what changes between two reads of an unchanged Loom: its uptime, and when a measure was computed."""
    if path == "/info":
        return {k: v for k, v in body.items() if k != "uptime_seconds"}
    return {name: no_clock(report) for name, report in body.items()} if path == "/reports" else body


def test_handshake_and_one_tool_per_call():
    with mcp_session() as client:
        hello = client.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        client.raw(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))  # no reply to a notification
        tools = client.ask("tools/list")["result"]["tools"]  # so the next reply read is this one's

    assert hello["result"]["protocolVersion"] == "2025-06-18" and "tools" in hello["result"]["capabilities"]
    assert {t["name"] for t in tools} == set(SCHEMAS)
    assert all(t["description"] for t in tools)


def test_schemas_and_hints_are_pinned():
    with mcp_here() as client:
        tools = {t["name"]: t for t in client.ask("tools/list")["result"]["tools"]}

    for name, (required, properties) in SCHEMAS.items():
        schema = tools[name]["inputSchema"]
        assert schema["type"] == "object" and sorted(schema["required"]) == sorted(required), name
        assert {k: v["type"] for k, v in schema["properties"].items()} == properties, name
        assert tools[name]["annotations"] == {"readOnlyHint": name not in WRITES}, name


def test_reads_are_what_loom_serves(loom, launched):
    pairs = [("loom_health", "/health"), ("loom_info", "/info"), ("loom_status", "/status"),
             ("loom_definition", "/definition"), ("loom_reports", "/reports"), ("loom_proposals", "/proposals"),
             ("loom_cycles", "/cycles")]

    for tool, path in pairs:
        error, text = launched.call(tool)
        assert not error and steady(path, json.loads(text)) == steady(path, loom.client.get(f"{loom.base}{path}").json()), tool
    assert json.loads(launched.call("loom_definition")[1])["name"] == "plugin-test-agent"
    error, text = launched.call("loom_report", name="events")
    assert not error and no_clock(json.loads(text)) == no_clock(loom.client.get(f"{loom.base}/reports/events").json())


def test_signals_pass_their_filters(loom, mcp):
    direct = loom.client.get(f"{loom.base}/signals", params={"to": "nobody"}).json()

    assert json.loads(mcp.call("loom_signals", to="nobody")[1]) == direct == []
    error, text = mcp.call("loom_signals", to="nobody", kind="signal.ack", acked=False, correlation_id="c1", limit=5)
    assert not error and json.loads(text) == []  # a boolean and an integer are still ones to Loom
    error, text = mcp.call("loom_signals", to="nobody", kind="no-such-kind")
    assert error and text.startswith("HTTP 422: ")  # the filter is Loom's to check


def test_run_cycle_starts_one(loom, mcp):
    before = loom.client.get(f"{loom.base}/cycles").json()["cycles"]

    error, text = mcp.call("loom_run_cycle", key="plugin-k1")
    started = json.loads(text)

    assert not error and started["key"] == "plugin-k1" and started["error"] is None
    cycles = loom.client.get(f"{loom.base}/cycles").json()["cycles"]  # Loom's own account: the cycle ran
    assert len(cycles) == len(before) + 1 and cycles[0]["cycle_id"] == started["cycle_id"]
    assert json.loads(mcp.call("loom_run_cycle", key="plugin-k1")[1]) == started  # a resent key returns the first
    assert len(loom.client.get(f"{loom.base}/cycles").json()["cycles"]) == len(cycles)
    one = json.loads(mcp.call("loom_cycle", cycle_id=started["cycle_id"])[1])
    assert one == loom.client.get(f"{loom.base}/cycles/{started['cycle_id']}").json()
    assert json.loads(mcp.call("loom_cycles")[1])["cycles"][0]["cycle_id"] == started["cycle_id"]
    status = json.loads(mcp.call("loom_status")[1])  # and the stored status reads back through the tool
    assert status == loom.client.get(f"{loom.base}/status").json()
    assert [o["objective"] for o in status["objectives"]] == ["noop"]


def test_paging_walks_the_cycles(loom, mcp):
    for key in ("page-1", "page-2"):
        mcp.call("loom_run_cycle", key=key)

    first = json.loads(mcp.call("loom_cycles", limit=1)[1])
    second = json.loads(mcp.call("loom_cycles", limit=1, cursor=first["next_cursor"])[1])

    assert len(first["cycles"]) == 1 and first["next_cursor"] and len(second["cycles"]) == 1
    assert second["cycles"][0]["cycle_id"] != first["cycles"][0]["cycle_id"]
    assert second == loom.client.get(f"{loom.base}/cycles", params={"limit": 1, "cursor": first["next_cursor"]}).json()


def test_add_observations_stores_a_record(loom, mcp):
    error, text = mcp.call("loom_add_observations", adapter=ADAPTER, records=[RECORD, "not an object"])

    assert not error and [o["status"] for o in json.loads(text)["records"]] == ["stored", "refused"]
    [row] = loom.rows("fields.session_id == 'mcp-sess'")  # read back from Loom, not through the tool
    assert row["fields"] == RECORD and row["source"] == ADAPTER
    error, text = mcp.call("loom_observations", select=["fields"], filter="fields.session_id == 'mcp-sess'")
    assert not error and json.loads(text)["rows"] == [{"fields": RECORD}]
    counted = json.loads(mcp.call("loom_report", name="events")[1])  # the measure over the log counts what was added
    assert counted["value"] == len(loom.rows()) and not counted["no_data"]


def test_paging_and_range_reach_loom(loom, mcp):
    where = "fields.session_id == 'range-sess'"
    records = [{"id": f"range-{n}", "kind": "tool_use", "session_id": "range-sess", "at": f"2026-03-01T00:00:0{n}Z"}
               for n in (1, 2, 3)]
    mcp.call("loom_add_observations", adapter=ADAPTER, records=records)

    seen, cursor = [], None
    for n in range(3):  # a page of one, then the cursor it gave
        page = json.loads(mcp.call("loom_observations", select=["fields"], filter=where, limit=1,
                                   **({"cursor": cursor} if cursor else {}))[1])
        seen += [r["fields"]["id"] for r in page["rows"]]
        cursor = page["next_cursor"]
        assert len(page["rows"]) == 1 and (cursor or n == 2)
    assert sorted(seen) == ["range-1", "range-2", "range-3"]
    window = {"select": ["fields"], "filter": where, "start": "2026-03-01T00:00:02+00:00", "end": "2026-03-01T00:00:03+00:00"}
    through = json.loads(mcp.call("loom_observations", **window)[1])
    assert through == loom.client.get(f"{loom.base}/observations", params=window).json()
    assert 0 < len(through["rows"]) < 3  # the window narrowed it


@pytest.mark.parametrize(
    ("tool", "arguments", "status", "reason"),
    [
        ("loom_observations", {}, 422, "Field required"),
        ("loom_observations", {"select": ["id"], "filter": "bad ("}, 400, "malformed filter"),
        ("loom_add_observations", {"adapter": "nope", "records": [{}]}, 422, "no adapter named 'nope'"),
        ("loom_add_observations", {"adapter": ADAPTER, "records": [{}], "actor": "x"}, 422, "extra_forbidden"),
        ("loom_run_cycle", {"key": ""}, 422, "string_too_short"),
        ("loom_cycle", {"cycle_id": "nope"}, 404, "unknown cycle"),
        ("loom_report", {"name": "nope"}, 404, "unknown measure"),
        ("loom_signals", {}, 422, "Field required"),
    ],
    ids=["no_select", "bad_filter", "unknown_adapter", "extra_key", "empty_key", "unknown_cycle", "unknown_measure",
         "no_reader"],
)
def test_loom_s_refusals_pass_through(mcp, tool, arguments, status, reason):
    error, text = mcp.call(tool, **arguments)

    assert error and text.startswith(f"HTTP {status}: ") and reason in text


def test_a_missing_path_argument_is_named(mcp):
    assert mcp.call("loom_cycle") == (True, "missing argument: cycle_id")
    assert mcp.call("loom_report") == (True, "missing argument: name")


def test_odd_characters_reach_loom(loom, mcp):
    record = {"id": "odd-1", "kind": "tool_use", "session_id": ODD, "at": "2026-03-02T00:00:00Z"}
    assert not mcp.call("loom_add_observations", adapter=ADAPTER, records=[record])[0]

    through = json.loads(mcp.call("loom_observations", select=["fields"], filter=f"fields.session_id == '{ODD}'")[1])

    assert [r["fields"]["session_id"] for r in through["rows"]] == [ODD]  # a CEL filter with every one of them
    error, text = mcp.call("loom_cycle", cycle_id="a+b&c#d e=f%g?h")  # a "/" would split the path for Loom's router
    assert error and "unknown cycle 'a+b&c#d e=f%g?h'" in text


def test_odd_characters_are_encoded():
    with sink() as wire, mcp_here(LOOM_TOKEN=ANY_TOKEN, LOOM_URL=wire.url) as client:
        client.call("loom_cycle", cycle_id=ODD)
        client.call("loom_observations", select=["id", ODD], filter=f"fields.s == '{ODD}'", start="2026-03-01T00:00:02+00:00")

    [cycle, observations] = [line.split(" ")[1] for line in wire.requests]  # GET <target> HTTP/1.1
    assert unquote(urlsplit(cycle).path) == f"/cycles/{ODD}" and urlsplit(cycle).path.count("/") == 2 and "#" not in cycle
    assert parse_qs(urlsplit(observations).query) == {
        "select": ["id", ODD], "filter": [f"fields.s == '{ODD}'"], "start": ["2026-03-01T00:00:02+00:00"]}


def test_non_ascii_arguments_reach_loom(loom, mcp):
    word = "sess-é日本"
    record = {"id": "wide-1", "kind": "tool_use", "session_id": word, "at": "2026-03-03T00:00:00Z"}
    assert not mcp.call("loom_add_observations", adapter=ADAPTER, records=[record])[0]

    [row] = loom.rows(f"fields.session_id == '{word}'")  # Loom's own read
    through = json.loads(mcp.call("loom_observations", select=["fields"], filter=f"fields.session_id == '{word}'")[1])

    assert row["fields"] == record and through["rows"] == [{"fields": record}]
    assert "unknown cycle 'é日本'" in mcp.call("loom_cycle", cycle_id="é日本")[1]


def test_a_503_names_the_fix(bare):
    # No store yet: reads answer empty, and a command is Loom's 503 saying what to run (ADR 0005 §10).
    with mcp_here(LOOM_TOKEN=bare.token, LOOM_URL=bare.base) as client:
        error, text = client.call("loom_run_cycle", key="k1")
        assert error and text.startswith("HTTP 503: ") and "python -m loom.core" in text
        error, text = client.call("loom_add_observations", adapter=ADAPTER, records=[RECORD])
        assert error and text.startswith("HTTP 503: ") and "python -m loom.core" in text
        error, text = client.call("loom_status")
        assert not error and json.loads(text)["objectives"] == []


@pytest.mark.parametrize(
    "name", ["approve_proposal", "reject_proposal", "loom_approve", "loom_reject", "loom_release_proposal", "approve"]
)
def test_a_release_tool_is_refused(name):
    # Nothing listens at this address: a tool that went to Loom would answer "cannot reach", not refuse the name.
    with mcp_here(LOOM_TOKEN=ANY_TOKEN, LOOM_URL=f"http://127.0.0.1:{free_port()}") as client:
        reply = client.ask("tools/call", {"name": name, "arguments": {"proposal_id": "p1", "actor": {"id": "x"}}})

    assert reply["error"]["code"] == -32602 and reply["error"]["message"] == f"unknown tool: {name}"


def test_only_two_things_are_written():
    served = runpy.run_path(str(PLUGIN / "mcp" / "loom_mcp.py"))["TOOLS"]

    assert {(m, p) for m, p, *_ in served.values() if m != "GET"} == {
        ("POST", "/cycles"), ("POST", "/observations"), ("POST", "/conversations"), ("POST", "/conversations/{conversation_id}/turns"),
    }
    assert not [n for n in served if any(w in n for w in ("approve", "reject", "release"))]


@pytest.mark.parametrize("url", [None, ""], ids=["unset", "empty"])
def test_no_loom_url_says_so(url):
    # `${LOOM_URL:-}` in `.mcp.json` hands an unset address over as an empty one.
    with mcp_here(**({} if url is None else {"LOOM_TOKEN": ANY_TOKEN, "LOOM_URL": url})) as client:
        error, text = client.call("loom_status")
        tools = client.ask("tools/list")["result"]["tools"]

    assert error and "LOOM_URL" in text and "LOOM_TOKEN" in text and "must both be set" in text and {t["name"] for t in tools} == set(SCHEMAS)


def test_loom_down_is_an_error_not_a_crash():
    with mcp_session(LOOM_TOKEN=ANY_TOKEN, LOOM_URL=f"http://127.0.0.1:{free_port()}") as client:
        error, text = client.call("loom_status")
        assert error and text.startswith("cannot reach Loom at http://127.0.0.1:")
        assert client.ask("ping")["result"] == {}  # still serving


def test_a_proxy_is_not_asked(loom):
    with mcp_here(LOOM_TOKEN=loom.token, LOOM_URL=loom.base, **dead_proxy_env()) as client:  # Loom's address is explicit
        error, text = client.call("loom_health")

    assert not error and json.loads(text)["status"] == "ok"


def test_a_long_call_does_not_block_a_ping():
    with sink(delay=3) as slow, mcp_session(LOOM_TOKEN=ANY_TOKEN, LOOM_URL=slow.url) as client:
        call = client.send("tools/call", {"name": "loom_run_cycle", "arguments": {"key": "slow"}})
        ping = client.send("ping")
        started = time.monotonic()

        answered = client.reply(timeout=2)  # the ping, while the cycle is still in flight
        waited = time.monotonic() - started
        finished = client.reply()

    assert answered["id"] == ping and waited < 2
    assert finished["id"] == call and finished["result"]["isError"] is False


def test_bad_messages_do_not_end_it():
    with mcp_session() as client:
        for bad in (b"not json", b"\xff\xfe not utf-8 \xc3\x28", b"[" * 200_000):  # the second used to end the server
            client.raw(bad)
            assert client.reply()["error"]["code"] == -32700, bad[:20]
        for bad in (b"5", b'"x"', b"null", b"[1]", b"[]"):
            client.raw(bad)
            assert client.reply() == {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        client.raw(json.dumps({"jsonrpc": "2.0", "method": "no/such/notification"}))  # no reply to a notification
        client.raw(json.dumps({"jsonrpc": "2.0", "id": 99, "result": {}}))  # nor to a response, which asks nothing
        assert client.ask("no/such/method")["error"]["code"] == -32601
        assert client.ask("ping", [])["error"] == {"code": -32602, "message": "params must be an object"}
        assert client.ask("tools/call", {"name": "loom_status", "arguments": []})["error"]["code"] == -32602
        assert client.ask("tools/call", {"name": None})["error"]["message"] == "unknown tool: None"
        crashed = client.ask("tools/call", {"name": [], "arguments": {}})  # unhashable: the catch-all, with its id
        assert crashed["error"]["code"] == -32603 and crashed["error"]["message"].startswith("internal error: ")
        assert client.ask("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-11-25"
        assert client.ask("ping")["result"] == {}
