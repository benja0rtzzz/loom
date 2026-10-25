"""A stdlib MCP server for the bridge's tests: JSON-RPC over stdio, one tool for each way a server can go wrong.

`python mcp_fixture_server.py [mode] [arguments...]`: the `where` tool reports its directory, arguments, environment and
pid, so a test sees what the bridge gave the process. A mode other than `normal` breaks the handshake instead: `silent`
never answers `initialize`, `exit` dies before it, `version` answers with a protocol no client speaks, `notools` declares
no tools and `paged` lists its tools over two pages; `files` adds the three file tools of the reference file server that a
native worker's test drives (`read_text_file`, `search_files`, `edit_file`), over the folder it runs in. It logs a banner to stderr
as the reference file server does: stderr is diagnostics, never protocol.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

MODE = sys.argv[1] if len(sys.argv) > 1 else "normal"


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def result(rid, body):
    send({"jsonrpc": "2.0", "id": rid, "result": body})


def text(rid, body, **extra):
    result(rid, {"content": [{"type": "text", "text": body}], **extra})


def echo(rid, args):
    text(rid, "echo: " + args["text"])


def where(rid, args):
    text(rid, json.dumps({"cwd": os.getcwd(), "argv": sys.argv[2:], "env": dict(os.environ), "pid": os.getpid()}))


def fail(rid, args):
    text(rid, "disk on fire", isError=True)


def huge(rid, args):
    text(rid, "x" * args["size"])


def image(rid, args):
    result(rid, {"content": [{"type": "text", "text": "see below"}, {"type": "image", "data": "AAAA", "mimeType": "image/png"}]})


def rpcerror(rid, args):
    send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "no such tool"}})


def garbage(rid, args):
    sys.stdout.write("this is not json\n")
    sys.stdout.flush()


def shapeless(rid, args):
    send({"jsonrpc": "2.0", "id": rid})


def wrongid(rid, args):
    result(rid + 100, {"content": []})


def chatty(rid, args):
    send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "warming up"}})
    send({"jsonrpc": "2.0", "id": "p", "method": "ping"})
    send({"jsonrpc": "2.0", "id": "r", "method": "roots/list"})
    text(rid, json.dumps([json.loads(sys.stdin.readline()) for _ in range(2)]))


def die(rid, args):
    sys.stderr.write("segfault in the tool\n")
    sys.stderr.flush()
    os._exit(7)


def hang(rid, args):
    sleeper = subprocess.Popen(["sleep", "3600"])
    with open("sleeper.pid", "w") as pid_file:
        pid_file.write(str(sleeper.pid))
    time.sleep(3600)


def read_text_file(rid, args):
    text(rid, Path(args["path"]).read_text())


def search_files(rid, args):
    found = sorted(str(p.resolve()) for p in Path(args["path"]).resolve().glob(args["pattern"]) if p.is_file())
    text(rid, "\n".join(found) or "No matches found")


def edit_file(rid, args):
    target = Path(args["path"])
    body = target.read_text()
    for edit in args["edits"]:
        if edit["oldText"] not in body:
            return text(rid, "Could not find exact match for edit", isError=True)
        body = body.replace(edit["oldText"], edit["newText"], 1)
    target.write_text(body)
    text(rid, f"edited {args['path']}")


TOOLS = {f.__name__: f for f in (echo, where, fail, huge, image, rpcerror, garbage, shapeless, wrongid, chatty, die, hang)}
if MODE == "files":
    TOOLS.update({f.__name__: f for f in (read_text_file, search_files, edit_file)})


def listing(cursor):
    names = list(TOOLS)
    if MODE == "paged":
        names = names[:1] if cursor is None else names[1:]
    page = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in names]}
    if MODE == "paged" and cursor is None:
        page["nextCursor"] = "second"
    return page


def main():
    sys.stderr.write("fixture server running on stdio\n")
    sys.stderr.flush()
    for line in sys.stdin:
        message = json.loads(line)
        method, rid, params = message.get("method"), message.get("id"), message.get("params", {})
        if method == "initialize":
            if MODE == "silent":
                time.sleep(3600)
            if MODE == "exit":
                sys.stderr.write("refusing to start\n")
                sys.exit(3)
            result(rid, {
                "protocolVersion": "1999-01-01" if MODE == "version" else params["protocolVersion"],
                "capabilities": {} if MODE == "notools" else {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            })
        elif method == "tools/list":
            result(rid, listing(params.get("cursor")))
        elif method == "tools/call" and params["name"] in TOOLS:
            TOOLS[params["name"]](rid, params.get("arguments", {}))
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no such method"}})


main()
