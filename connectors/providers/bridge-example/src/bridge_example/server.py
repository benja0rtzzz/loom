"""bridge-example: minimal stdlib-only reference inference bridge.

One route, `POST /chat/completions`, backed by canned/deterministic
responses -- just enough OpenAI-compatible surface to pass
loom-bridge-kit's conformance checks (kit/README.md). Mirrors
tap-example's role in `connectors/adapters`: copy it to start a real bridge; the
kit's own end-to-end test drives this as a subprocess.

A system message asking for a `proposals`/`output` JSON object (the
structured-output mechanism the Loom core actually uses, see
the providers charter) gets a canned fenced-JSON emission
back; anything else gets a canned text reply. A malformed request (no
`messages`) gets a 400 with an OpenAI-style error body.
"""

from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_STRUCTURED_MARKERS = ("proposals", "output")


def _is_structured_request(messages: list[dict[str, Any]]) -> bool:
    for message in messages:
        if message.get("role") != "system":
            continue
        content = message.get("content", "")
        if isinstance(content, str) and all(marker in content for marker in _STRUCTURED_MARKERS):
            return True
    return False


def _validate_messages(payload: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not isinstance(payload, dict):
        return None, "request body must be a JSON object"
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None, "'messages' must be a non-empty list"
    for message in messages:
        if (
            not isinstance(message, dict)
            or not isinstance(message.get("role"), str)
            or not isinstance(message.get("content"), str)
        ):
            return None, "every message must be an object with string 'role' and 'content'"
    return messages, None


def _completion_text(messages: list[dict[str, Any]]) -> str:
    if _is_structured_request(messages):
        return '```json\n{"proposals": [], "output": {"note": "ok"}}\n```'
    last_user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
    return f"canned reply to: {last_user}"[:500]


class Handler(BaseHTTPRequestHandler):
    server_version = "bridge-example/0.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # quiet -- the kit doesn't need request logs on stdout/stderr

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/chat/completions":
            self._send_json(404, {"error": {"message": f"no such route: {self.path}", "type": "not_found"}})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            self._send_json(
                400, {"error": {"message": "request body is not valid JSON", "type": "invalid_request_error"}}
            )
            return

        messages, error = _validate_messages(payload)
        if error is not None:
            self._send_json(400, {"error": {"message": error, "type": "invalid_request_error"}})
            return
        assert messages is not None

        model = payload.get("model") or "bridge-example"
        text = _completion_text(messages)
        prompt_tokens = sum(len(m["content"].split()) for m in messages)
        completion_tokens = len(text.split())
        self._send_json(
            200,
            {
                "id": "bridge-example-0",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bridge-example")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"bridge-example listening on http://{args.host}:{httpd.server_address[1]}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
