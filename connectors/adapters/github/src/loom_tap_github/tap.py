"""Reads one GitHub repository with a read-only token: issues, pull requests and labels.

Arguments: `--config <file>` (JSON `{"token": ...}`, written by Loom from the adapter's `secret_ref`),
`--repo owner/name`, `--api-url` (https://api.github.com; an http loopback URL is allowed for tests).
Only GET is sent, only to that host: a redirect, or a page link elsewhere, is an error. The read is
buffered and stateless: any failed request exits 1 with nothing on stdout, and the token is never
printed. Streams, with their key in brackets:
- issues [number]: number, title, state, labels, milestone, body, checklist, checklist_open, created_at,
  updated_at, closed_at, url. A checklist entry is {section, text, checked, depth}: a `- [ ]` line outside
  code fences, `section` the `##` heading it sits under as the tracker names it, nested lines deeper.
  checklist_open counts the unchecked entries of the `checklist` section, whatever their depth.
- pull_requests [number]: number, title, state, draft, base, head_sha, head_ref, labels, merged
  (merged_at is set, whoever merged it), merged_at, merged_by (login; merged ones), merge_commit_sha
  (merged ones), the times, url.
- labels [name]: name, color, description, default. GitHub gives a label no time.
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_API = "https://api.github.com"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_REPO = re.compile(r"[\w-][\w.-]*/[\w-][\w.-]*")
_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')
_TASK = re.compile(r"([ \t]*)[-*+][ \t]+\[([ xX])\][ \t]*(.*)")
_HEADING = re.compile(r" {0,3}##[ \t]+[^ \t]")
_FENCE = re.compile(r" *(`{3,}|~{3,})")
_LOWER = {ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
_TOKEN = re.compile(r"[!-~]+")
_NULL = ["string", "null"]


class TapError(Exception):
    """The read cannot be trusted: exit 1, nothing on stdout."""


def _name(heading: str) -> str:
    """A `## ` heading's name as scripts/tracker.py reads it: one trailing `(remark)` then one `:` off, ASCII lowercase."""
    text = re.sub(r"[ \t]*\([^)]*\)$", "", heading.lstrip(" ")[2:].strip(" \t"), count=1)
    return re.sub(r"[ \t]+", " ", re.sub(r"[ \t]*:$", "", text, count=1).translate(_LOWER))


def _checklist(body: str) -> list[dict[str, Any]]:
    """The task lines of an issue body as the tracker reads them: `-`, `*` or `+` bullets with a box, outside code
    fences (a fence closes with its own character, as long as it opened), each with the `##` section it sits under."""
    found, indents, section, fence = [], [], None, ""
    for line in (raw.removesuffix("\r") for raw in body.split("\n")):
        if m := _FENCE.match(line):
            if not fence:
                fence = m[1]
            elif m[1][0] == fence[0] and len(m[1]) >= len(fence) and not line[m.end():].strip(" \t"):
                fence = ""
        elif fence:
            continue
        elif _HEADING.match(line):
            section, indents = _name(line), []
        elif m := _TASK.fullmatch(line):
            indent = len(m[1].expandtabs(4))
            while indents and indents[-1] >= indent:
                indents.pop()
            found.append({"section": section, "text": " ".join(m[3].split()), "checked": m[2] != " ", "depth": len(indents)})
            indents.append(indent)
    return found


def _why(exc: BaseException) -> str:
    """What failed, in words that cannot carry a request header: http.client puts the header in some messages."""
    cause = exc.reason if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException) else exc
    return type(cause).__name__ + (f": {cause.strerror}" if isinstance(cause, OSError) and cause.strerror else "")


class _Refuse(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Github:
    def __init__(self, api_url: str, token: str) -> None:
        parts = urllib.parse.urlsplit(api_url)
        loopback = parts.scheme == "http" and parts.hostname in _LOOPBACK
        if not loopback and (parts.scheme, parts.hostname, parts.port) != ("https", "api.github.com", None):
            raise TapError(f"--api-url must be {_API} (or an http loopback URL), not {api_url}")
        self._origin = (parts.scheme, parts.netloc)
        self._base = f"{parts.scheme}://{parts.netloc}"
        handlers: list[Any] = [_Refuse()] + ([urllib.request.ProxyHandler({})] if loopback else [])
        self._opener = urllib.request.build_opener(*handlers)
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "loom-tap-github"}

    def get(self, url: str) -> tuple[Any, str | None]:
        """One GET: (decoded JSON, the next page's URL)."""
        if urllib.parse.urlsplit(url)[:2] != self._origin:
            raise TapError(f"a link leaves the API host, not followed: {url}")
        path = urllib.parse.urlsplit(url).path
        try:
            with self._opener.open(urllib.request.Request(url, headers=self._headers, method="GET"), timeout=30) as reply:
                link = _NEXT.search(reply.headers.get("Link", ""))
                return json.load(reply), link[1] if link else None
        except urllib.error.HTTPError as exc:
            remaining, reset = exc.headers.get("X-RateLimit-Remaining"), exc.headers.get("X-RateLimit-Reset")
            if exc.code in (403, 429) and remaining == "0":
                raise TapError(f"GET {path}: rate limited, resets at epoch {reset}") from None
            note = {401: " (token rejected: revoked or expired?)"}.get(exc.code, "")
            raise TapError(f"GET {path}: HTTP {exc.code}{note}: {exc.read(300).decode('utf-8', 'replace')}") from None
        except (OSError, ValueError, http.client.HTTPException) as exc:  # unreachable, cut short, not JSON
            raise TapError(f"GET {path}: {_why(exc)}") from None

    def one(self, path: str) -> dict[str, Any]:
        return self.get(f"{self._base}{path}")[0]

    def pages(self, path: str, **params: str) -> list[dict[str, Any]]:
        url, seen, items = f"{self._base}{path}?{urllib.parse.urlencode({**params, 'per_page': 100})}", set(), []
        while url:
            if url in seen:
                raise TapError(f"GET {path}: pagination loops at {url}")
            seen.add(url)
            page, url = self.get(url)
            if not isinstance(page, list):
                raise TapError(f"GET {path}: expected a list, got {type(page).__name__}")
            items += page
        return items


def _issue(item: dict[str, Any]) -> dict[str, Any]:
    body = item.get("body") or ""
    checklist = _checklist(body)
    open_lines = sum(1 for entry in checklist if entry["section"] == "checklist" and not entry["checked"])
    return {"number": item["number"], "title": item["title"], "state": item["state"],
            "labels": [label["name"] for label in item["labels"]], "milestone": (item["milestone"] or {}).get("title"),
            "body": body, "checklist": checklist, "checklist_open": open_lines, "created_at": item["created_at"],
            "updated_at": item["updated_at"], "closed_at": item["closed_at"], "url": item["html_url"]}


def _pull(item: dict[str, Any], detail: dict[str, Any] | None) -> dict[str, Any]:
    return {"number": item["number"], "title": item["title"], "state": item["state"], "draft": item["draft"],
            "base": item["base"]["ref"], "head_sha": item["head"]["sha"], "head_ref": item["head"]["ref"],
            "labels": [label["name"] for label in item["labels"]], "merged": item["merged_at"] is not None,
            "merged_at": item["merged_at"], "merged_by": ((detail or {}).get("merged_by") or {}).get("login"),
            "merge_commit_sha": item["merge_commit_sha"] if item["merged_at"] else None, "created_at": item["created_at"],
            "updated_at": item["updated_at"], "closed_at": item["closed_at"], "url": item["html_url"]}


def _schema(stream: str, key: str, times: list[str], fields: dict[str, Any]) -> dict[str, Any]:
    properties = {name: {"type": kind} for name, kind in fields.items()}
    for name in times:
        properties[name]["format"] = "date-time"
    return {"type": "SCHEMA", "stream": stream, "key_properties": [key],
            "schema": {"type": "object", "properties": properties}}


def collect(github: Github, repo: str) -> list[dict[str, Any]]:
    issues = [_issue(i) for i in github.pages(f"/repos/{repo}/issues", state="all", sort="created", direction="asc")
              if "pull_request" not in i]
    pulls = []
    for item in github.pages(f"/repos/{repo}/pulls", state="all", sort="created", direction="asc"):
        detail = github.one(f"/repos/{repo}/pulls/{item['number']}") if item["merged_at"] else None
        pulls.append(_pull(item, detail))
    labels = [{key: label[key] for key in ("name", "color", "description", "default")}
              for label in github.pages(f"/repos/{repo}/labels")]
    issue_fields = {"number": "integer", "title": "string", "state": "string", "labels": "array",
                    "milestone": _NULL, "body": "string", "checklist": "array", "checklist_open": "integer",
                    "created_at": "string",
                    "updated_at": "string", "closed_at": _NULL, "url": "string"}
    pull_fields = {"number": "integer", "title": "string", "state": "string", "draft": "boolean", "base": "string",
                   "head_sha": "string", "head_ref": "string", "labels": "array", "merged": "boolean",
                   "merged_at": _NULL, "merged_by": _NULL,
                   "merge_commit_sha": _NULL, "created_at": "string", "updated_at": "string",
                   "closed_at": _NULL, "url": "string"}
    label_fields = {"name": "string", "color": "string", "description": _NULL, "default": "boolean"}
    times = ["created_at", "updated_at", "closed_at"]
    return [_schema("issues", "number", times, issue_fields), _schema("pull_requests", "number", times, pull_fields),
            _schema("labels", "name", [], label_fields),
            *({"type": "RECORD", "stream": "issues", "record": r} for r in issues),
            *({"type": "RECORD", "stream": "pull_requests", "record": r} for r in pulls),
            *({"type": "RECORD", "stream": "labels", "record": r} for r in labels)]


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loom-tap-github")
    parser.add_argument("--config", required=True, type=Path, help='JSON file {"token": "..."}')
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--api-url", default=_API)
    args = parser.parse_args(argv)
    token = ""
    try:
        if not _REPO.fullmatch(args.repo):
            raise TapError(f"--repo must be owner/name, not {args.repo!r}")
        token = _token(args.config)
        messages = collect(Github(args.api_url, token), args.repo)
    except (TapError, KeyError, TypeError) as exc:  # a KeyError or TypeError: GitHub's reply is not the shape read
        said = str(exc) if isinstance(exc, TapError) else f"unexpected response shape ({exc!r})"
        print(f"loom-tap-github: {said.replace(token, '***') if token else said}", file=sys.stderr)
        return 1
    sys.stdout.write("".join(json.dumps(m) + "\n" for m in messages))
    return 0


def _token(config: Path) -> str:
    try:
        token = json.loads(config.read_text(encoding="utf-8")).get("token")
    except (OSError, ValueError, AttributeError) as exc:
        raise TapError(f"cannot read the token from --config: {type(exc).__name__}") from None
    if not isinstance(token, str) or not token:
        raise TapError('--config holds no "token"')
    if not _TOKEN.fullmatch(token):
        raise TapError('the "token" in --config holds whitespace or a control character')
    return token


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
