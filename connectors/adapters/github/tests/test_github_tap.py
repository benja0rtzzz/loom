"""The GitHub tap against payloads hand-built in GitHub's shape, served by a loopback server (no call leaves the machine).

The payloads carry the field names GitHub returns (the REST API, version 2022-11-28), the extras the tap ignores
included. The server answers as GitHub does: `state` defaults to open, `per_page` to 30, and a next page is linked.
Rule 1 of goal 2: only GET, only to the API host, a failed read (token revoked, rate limit, cut body) leaves nothing
on stdout, and the token never reaches stdout or stderr.
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from loom_tap_github import tap
from loom_tap_kit import assert_tap_conforms

TOKEN = "recorded-token-0000"
REPO = "example/loom"
USER = {"login": "octocat", "id": 583231, "node_id": "MDQ6VXNlcjU4MzIzMQ==", "type": "User", "site_admin": False,
        "url": "https://api.github.com/users/octocat", "html_url": "https://github.com/octocat"}
LABEL = {"id": 208045946, "node_id": "MDU6TGFiZWwyMDgwNDU5NDY=", "url": f"https://api.github.com/repos/{REPO}/labels/gates",
         "name": "gates", "color": "ededed", "default": False, "description": "Changes how we work"}
MILESTONE = {"url": f"https://api.github.com/repos/{REPO}/milestones/1", "id": 1002604, "number": 1, "title": "Loom builds Loom",
             "description": "The theme", "creator": USER, "open_issues": 1, "closed_issues": 1, "state": "open",
             "created_at": "2026-10-01T09:00:00Z", "updated_at": "2026-10-10T09:00:00Z", "due_on": None, "closed_at": None}
BODY = ("## Why\r\nThe loop runs by hand.\r\n\r\n## Checklist (proof: a test)\r\n- [x] The harness type: task in, session out.\r\n"
        "- [ ] Adapters: GitHub, git, the suite.\r\n  - [ ] A nested line.\r\n- [X] Objective, ticked in capitals.\r\n\r\n"
        "## Tricky cases to test\r\n- [ ] A session lost mid-task resumes.\r\n\r\n## Done\r\n- [ ] A guided walkthrough.\r\n")
ISSUE = {
    "url": f"https://api.github.com/repos/{REPO}/issues/2", "repository_url": f"https://api.github.com/repos/{REPO}",
    "labels_url": f"https://api.github.com/repos/{REPO}/issues/2/labels{{/name}}",
    "comments_url": f"https://api.github.com/repos/{REPO}/issues/2/comments",
    "events_url": f"https://api.github.com/repos/{REPO}/issues/2/events", "html_url": f"https://github.com/{REPO}/issues/2",
    "id": 3_481_220_551, "node_id": "I_kwDOPq9F0s7Pq1wH", "number": 2, "title": "The dev loop on Claude Code",
    "user": USER, "labels": [LABEL], "state": "open", "locked": False, "assignee": None, "assignees": [],
    "milestone": MILESTONE, "comments": 0, "created_at": "2026-10-04T15:12:31Z", "updated_at": "2026-10-16T21:40:02Z",
    "closed_at": None, "author_association": "OWNER", "active_lock_reason": None, "body": BODY,
    "reactions": {"url": f"https://api.github.com/repos/{REPO}/issues/2/reactions", "total_count": 0, "+1": 0},
    "timeline_url": f"https://api.github.com/repos/{REPO}/issues/2/timeline", "performed_via_github_app": None,
    "state_reason": None}
ISSUE_CLOSED = {**ISSUE, "number": 1, "id": 3_481_220_001, "title": "Genesis", "state": "closed", "labels": [], "milestone": None,
                "body": None, "closed_at": "2026-10-05T08:00:00Z", "updated_at": "2026-10-05T08:00:00Z",
                "html_url": f"https://github.com/{REPO}/issues/1", "state_reason": "completed"}
ISSUE_OF_A_PULL = {**ISSUE, "number": 7, "id": 3_481_220_700, "title": "A pull request, listed as an issue",
                   "pull_request": {"url": f"https://api.github.com/repos/{REPO}/pulls/7", "merged_at": None}}


def ref(label, name, sha):
    return {"label": f"example:{label}", "ref": name, "sha": sha, "user": USER,
            "repo": {"id": 1, "name": "loom", "full_name": REPO, "private": False, "owner": USER}}


def pull(number, **over):
    return {"url": f"https://api.github.com/repos/{REPO}/pulls/{number}", "id": 2_000_000 + number, "number": number,
            "html_url": f"https://github.com/{REPO}/pull/{number}", "state": "open", "locked": False,
            "title": f"Goal {number}", "user": USER, "body": "Refs the goal issue", "created_at": "2026-10-10T10:00:00Z",
            "updated_at": "2026-10-11T10:00:00Z", "closed_at": None, "merged_at": None, "merge_commit_sha": None,
            "assignee": None, "assignees": [], "requested_reviewers": [], "labels": [], "milestone": None, "draft": False,
            "head": ref(f"goal-{number}", f"goal/{number}-x", f"{number:040d}"[::-1]), "base": ref("main", "main", "b" * 40),
            "author_association": "OWNER", "auto_merge": None, "active_lock_reason": None, **over}


PULL_OPEN = pull(8, labels=[LABEL], draft=True)
PULL_MERGED = pull(6, state="closed", closed_at="2026-10-12T10:00:00Z", merged_at="2026-10-12T10:00:00Z",
                   merge_commit_sha="c" * 40, updated_at="2026-10-12T10:00:00Z")
PULL_MERGED_DETAIL = {**PULL_MERGED, "merged": True, "merged_by": {**USER, "login": "someone-else"}, "commits": 3}
PULL_CLOSED = pull(5, state="closed", closed_at="2026-10-09T10:00:00Z", updated_at="2026-10-09T10:00:00Z",
                   merge_commit_sha="d" * 40)  # GitHub fills it for a closed, unmerged pull request too
FAILURES = {401: (401, {"message": "Bad credentials"}, {}),
            403: (403, {"message": "API rate limit exceeded"}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1781700000"})}


def filler(n):
    return {**ISSUE, "number": n, "id": 3_481_221_000 + n, "title": f"Filler {n}", "body": "", "labels": [], "milestone": None,
            "state": "closed" if n % 2 else "open", "closed_at": "2026-10-06T00:00:00Z" if n % 2 else None,
            "html_url": f"https://github.com/{REPO}/issues/{n}"}


ISSUES, PULLS, LABELS = f"/repos/{REPO}/issues", f"/repos/{REPO}/pulls", f"/repos/{REPO}/labels"
LABEL_BUG = {**LABEL, "name": "bug", "default": True, "description": None}
LISTS = {ISSUES: [ISSUE_CLOSED, ISSUE, *(filler(n) for n in range(10, 112)), ISSUE_OF_A_PULL],
         PULLS: [PULL_CLOSED, PULL_MERGED, PULL_OPEN], LABELS: [LABEL, LABEL_BUG]}
DETAIL = {(f"{PULLS}/6", "1"): (200, PULL_MERGED_DETAIL, {})}


class Replay:
    """A loopback HTTP server answering as GitHub does. `lists[path]` is a list endpoint: filtered by `state` (open unless
    asked), cut by `per_page` (30 unless asked), the next page linked. `fixed[(path, page)]` is one answer, a body that is
    JSON or raw bytes, which takes the place of the list."""

    def __init__(self, lists, fixed):
        self.requests, self.lists, self.fixed, replay = [], lists, fixed, self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                replay.requests.append(("GET", self.path, self.headers.get("Authorization")))
                url, query = urlsplit(self.path), parse_qs(urlsplit(self.path).query)
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self.send(*FAILURES[401])
                page = query.get("page", ["1"])[0]
                if (url.path, page) in replay.fixed:
                    return self.send(*replay.fixed[url.path, page])
                if url.path in replay.lists:
                    return self.send(*replay.listed(url.path, query))
                self.send(404, {"message": "Not Found"}, {})

            def other(self):
                replay.requests.append((self.command, self.path, self.headers.get("Authorization")))
                self.send(405, {"message": "read only"}, {})

            do_POST = do_PUT = do_PATCH = do_DELETE = other

            def send(self, status, body, headers):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for key, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def listed(self, path, query):
        items, state = self.lists[path], query.get("state", ["open"])[0]
        items = [i for i in items if state == "all" or i.get("state", state) == state]
        size, page = int(query.get("per_page", ["30"])[0]), int(query.get("page", ["1"])[0])
        headers = {}
        if len(items) > page * size:
            link = lambda n, rel: f'<{self.base}{path}?{urlencode({**{k: v[0] for k, v in query.items()}, "page": n})}>; rel="{rel}"'
            headers["Link"] = f'{link(page + 1, "next")}, {link(-(-len(items) // size), "last")}'
        return 200, items[(page - 1) * size: page * size], headers

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def serve():
    started = []

    def start(lists=None, fixed=None):
        started.append(Replay(LISTS if lists is None else lists, {**DETAIL, **(fixed or {})}))
        return started[-1]
    yield start
    for replay in started:
        replay.close()


@pytest.fixture
def config(tmp_path):
    return token_file(tmp_path / "config.json", TOKEN)


def token_file(path, token):
    path.write_text(json.dumps({"token": token}))
    path.chmod(0o600)
    return path


def command(replay, config, *extra):
    return ["--config", str(config), "--repo", REPO, "--api-url", replay.base, *extra]


def read(replay, config, capsys, *extra):
    code = tap.run(command(replay, config, *extra))
    out, err = capsys.readouterr()
    assert TOKEN not in out + err, "the token reached stdout or stderr"
    records = {}
    for line in out.splitlines():
        m = json.loads(line)
        if m["type"] == "RECORD":
            records.setdefault(m["stream"], []).append(m["record"])
    return code, records, out, err


def queries(replay, path):
    return [parse_qs(urlsplit(p).query) for _, p, _ in replay.requests if urlsplit(p).path == path]


def test_conforms_to_the_kit(serve, config):
    argv = [sys.executable, "-m", "loom_tap_github.tap", *command(serve(), config)]
    result = assert_tap_conforms(argv, require_state=False)
    assert {m["stream"] for m in result.messages_of_type("SCHEMA")} == {"issues", "pull_requests", "labels"}


def test_the_stream_keys_are_pinned(serve, config, capsys):
    tap.run(command(serve(), config))
    schemas = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    keys = {m["stream"]: m["key_properties"] for m in schemas if m["type"] == "SCHEMA"}
    assert keys == {"issues": ["number"], "pull_requests": ["number"], "labels": ["name"]}


def test_issues_in_the_real_shape(serve, config, capsys):
    code, records, _, _ = read(serve(), config, capsys)
    assert code == 0 and [i["number"] for i in records["issues"]] == [1, 2, *range(10, 112)]  # the pull request left out
    assert records["issues"][1] == {
        "number": 2, "title": "The dev loop on Claude Code", "state": "open", "labels": ["gates"], "milestone": "Loom builds Loom",
        "body": BODY, "created_at": "2026-10-04T15:12:31Z", "updated_at": "2026-10-16T21:40:02Z", "closed_at": None,
        "url": f"https://github.com/{REPO}/issues/2", "checklist_open": 2,
        "checklist": [{"section": "checklist", "text": "The harness type: task in, session out.", "checked": True, "depth": 0},
                      {"section": "checklist", "text": "Adapters: GitHub, git, the suite.", "checked": False, "depth": 0},
                      {"section": "checklist", "text": "A nested line.", "checked": False, "depth": 1},
                      {"section": "checklist", "text": "Objective, ticked in capitals.", "checked": True, "depth": 0},
                      {"section": "tricky cases to test", "text": "A session lost mid-task resumes.", "checked": False, "depth": 0},
                      {"section": "done", "text": "A guided walkthrough.", "checked": False, "depth": 0}]}
    closed = records["issues"][0]
    assert (closed["state"], closed["labels"], closed["milestone"], closed["body"], closed["checklist"]) == ("closed", [], None, "", [])
    assert closed["checklist_open"] == 0


def test_open_lines_count_the_checklist():
    """Goal 2's objective reads this count: only unchecked entries of `## Checklist`, nested ones too, never a
    ticked one (in capitals too), a line of another section, or one inside a code fence."""
    body = ("## Why\n- [ ] not a checklist line\n\n## Checklist (proof)\n- [ ] one\n  - [ ] nested\n- [X] ticked\n- [x] ticked too\n"
            "```\n- [ ] fenced\n```\n\n## Tricky cases to test\n- [ ] another section\n\n## Done\n- [ ] the demo\n")
    assert tap._issue({**ISSUE, "body": body})["checklist_open"] == 2
    assert tap._issue({**ISSUE, "body": "## Checklist\n- [x] done\n"})["checklist_open"] == 0
    assert tap._issue({**ISSUE, "body": None})["checklist_open"] == 0
    assert tap._issue(ISSUE)["checklist_open"] == 2  # the real shape the stream test pins whole


def test_closed_items_arrive_in_pages(serve, config, capsys):
    replay = serve()
    _, records, _, _ = read(replay, config, capsys)
    assert {i["state"] for i in records["issues"]} == {"open", "closed"} and {p["state"] for p in records["pull_requests"]} == {"open", "closed"}
    assert [q.get("page", ["1"]) for q in queries(replay, ISSUES)] == [["1"], ["2"]]  # 105 items at 100 a page: two requests
    for path in (ISSUES, PULLS):
        assert all(q["state"] == ["all"] and q["per_page"] == ["100"] for q in queries(replay, path))
    assert queries(replay, LABELS) == [{"per_page": ["100"]}]


def test_checklist_sections_and_fences():
    body = ("## Checklist\n- [ ] one\n  - [x] two\n    - [ ] three\n  - [ ] back\n- [ ] four\n"
            "````python\n- [ ] in a four-backtick fence\n```\n- [ ] a shorter run does not close it\n"
            "~~~\n- [ ] nor does another character\n````\n- [ ] after the fence\n"
            "~~~\n## Not a heading\n- [ ] in a tilde fence\n```\n- [ ] a backtick run does not close it\n~~~~~\n- [ ] closed by a longer run\n"
            "1. [x] numbered, no task line\n- plain item\n- [ ]\n\t- [ ] tabbed\n"
            "### A sub-heading keeps the section\n- [ ] still under checklist\n"
            "## Done:\n- [ ] now done\n## Never (remark)\n- [x]   squeezed   blanks  \n")
    assert [(c["section"], c["text"], c["checked"], c["depth"]) for c in tap._checklist(body)] == [
        ("checklist", "one", False, 0), ("checklist", "two", True, 1), ("checklist", "three", False, 2),
        ("checklist", "back", False, 1), ("checklist", "four", False, 0), ("checklist", "after the fence", False, 0),
        ("checklist", "closed by a longer run", False, 0), ("checklist", "", False, 0), ("checklist", "tabbed", False, 1),
        ("checklist", "still under checklist", False, 0), ("done", "now done", False, 0), ("never", "squeezed blanks", True, 0)]


def test_a_box_before_any_heading():
    assert tap._checklist("- [ ] loose\r\n## Checklist\r\n- [ ] kept\r\n") == [
        {"section": None, "text": "loose", "checked": False, "depth": 0},
        {"section": "checklist", "text": "kept", "checked": False, "depth": 0}]


def test_pull_requests_in_the_real_shape(serve, config, capsys):
    _, records, _, _ = read(serve(), config, capsys)
    by_number = {p["number"]: p for p in records["pull_requests"]}
    assert set(by_number) == {5, 6, 8}
    assert by_number[8] == {
        "number": 8, "title": "Goal 8", "state": "open", "draft": True, "base": "main", "head_sha": PULL_OPEN["head"]["sha"],
        "head_ref": "goal/8-x", "labels": ["gates"], "merged": False, "merged_at": None, "merged_by": None,
        "merge_commit_sha": None, "created_at": "2026-10-10T10:00:00Z", "updated_at": "2026-10-11T10:00:00Z",
        "closed_at": None, "url": f"https://github.com/{REPO}/pull/8"}


def test_closed_pull_with_a_sha_not_merged(serve, config, capsys):
    closed = {p["number"]: p for p in read(serve(), config, capsys)[1]["pull_requests"]}[5]
    assert PULL_CLOSED["merge_commit_sha"] and PULL_CLOSED["merged_at"] is None
    assert (closed["state"], closed["merged"], closed["merged_by"], closed["merge_commit_sha"]) == ("closed", False, None, None)


def test_a_pull_merged_outside_is_merged(serve, config, capsys):
    replay = serve()
    merged = {p["number"]: p for p in read(replay, config, capsys)[1]["pull_requests"]}[6]
    assert (merged["merged"], merged["merged_at"], merged["merged_by"]) == (True, "2026-10-12T10:00:00Z", "someone-else")
    assert merged["merge_commit_sha"] == "c" * 40
    asked = [path for _, path, _ in replay.requests if "/pulls/" in path]
    assert asked == [f"{PULLS}/6"]


def test_labels_in_the_real_shape(serve, config, capsys):
    _, records, _, _ = read(serve(), config, capsys)
    assert records["labels"] == [
        {"name": "gates", "color": "ededed", "description": "Changes how we work", "default": False},
        {"name": "bug", "color": "ededed", "description": None, "default": True}]


def test_an_empty_repository_emits_no_record(serve, config, capsys):
    code, records, out, _ = read(serve({ISSUES: [], PULLS: [], LABELS: []}), config, capsys)
    assert code == 0 and records == {} and out.count("SCHEMA") == 3


def test_a_reread_emits_the_same_keys(serve, config, capsys):
    replay = serve()
    first = read(replay, config, capsys)[2]
    assert first and read(replay, config, capsys)[2] == first


def test_only_get_with_the_token(serve, config, capsys):
    replay = serve()
    read(replay, config, capsys)
    assert len(replay.requests) == 5 and {(m, a) for m, _, a in replay.requests} == {("GET", f"Bearer {TOKEN}")}


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("where", [(ISSUES, "2"), (PULLS, "1"), (f"{PULLS}/6", "1"), (LABELS, "1")])
def test_a_failed_read_emits_nothing(serve, config, capsys, where, status):
    code, _, out, err = read(serve(fixed={where: FAILURES[status]}), config, capsys)
    assert code == 1 and out == ""
    assert ("rate limited" if status == 403 else "token rejected") in err


CUT = (200, b'[{"name": "ga', {"Content-Length": "500"})
BROKEN = {
    "html": ((200, b"<html><body>Sign in</body></html>", {"Content-Type": "text/html"}), "JSONDecodeError"),
    "cut body": (CUT, "IncompleteRead"),
    "invalid utf-8": ((200, b"[\xc3(]", {}), "UnicodeDecodeError"),
}


@pytest.mark.parametrize("kind", sorted(BROKEN))
def test_a_broken_reply_fails_loudly(serve, config, capsys, kind):
    reply, name = BROKEN[kind]
    code, _, out, err = read(serve(fixed={(LABELS, "1"): reply}), config, capsys)
    assert (code, out, err) == (1, "", f"loom-tap-github: GET {LABELS}: {name}\n")


def test_a_refused_connection_fails_loudly(serve, config, capsys):
    gone = serve()
    gone.close()
    code, _, out, err = read(gone, config, capsys)
    assert (code, out, err) == (1, "", f"loom-tap-github: GET {ISSUES}: ConnectionRefusedError: Connection refused\n")


def test_an_echoed_token_is_hidden(serve, config, capsys):
    echo = (500, {"message": f"debug: Authorization: Bearer {TOKEN}"}, {})
    code, _, out, err = read(serve(fixed={(LABELS, "1"): echo}), config, capsys)
    assert code == 1 and out == "" and "HTTP 500" in err and "Authorization: Bearer ***" in err


@pytest.mark.parametrize("suffix", ["\n", " ", "\t", "\r\n", "\x00", "\x7f", " more"])
def test_a_token_with_whitespace_is_refused(serve, tmp_path, capsys, suffix):
    replay = serve()
    code, _, out, err = read(replay, token_file(tmp_path / "odd.json", TOKEN + suffix), capsys)
    assert (code, out) == (1, "") and "whitespace or a control character" in err and replay.requests == []


def test_an_off_host_link_is_not_followed(serve, config, capsys):
    other = serve({}, {})
    link = {"Link": f'<{other.base}/loot>; rel="next"'}
    code, _, out, err = read(serve(fixed={(ISSUES, "1"): (200, [ISSUE], link)}), config, capsys)
    assert code == 1 and out == "" and "leaves the API host" in err and other.requests == []


def test_a_redirect_is_not_followed(serve, config, capsys):
    other = serve({}, {})
    moved = (302, {}, {"Location": f"{other.base}/loot"})
    code, _, out, err = read(serve(fixed={(ISSUES, "1"): moved}), config, capsys)
    assert code == 1 and out == "" and "HTTP 302" in err and other.requests == []


@pytest.mark.parametrize("url", ["http://example.org", "https://example.org", "https://api.github.com.example.test",
                                 "https://api.github.com:8443", "http://api.github.com", "ftp://127.0.0.1"])
def test_the_token_goes_to_no_other_host(serve, config, capsys, url):
    replay = serve()
    assert tap.run(["--config", str(config), "--repo", REPO, "--api-url", url]) == 1
    assert "--api-url must be" in capsys.readouterr().err and replay.requests == []


def test_the_real_api_host_is_the_default(config):
    assert tap.Github("https://api.github.com", TOKEN)._base == "https://api.github.com"


def test_an_unexpected_shape_fails_loudly(serve, config, capsys):
    code, _, out, err = read(serve(fixed={(ISSUES, "1"): (200, [{"number": 3}], {})}), config, capsys)
    assert code == 1 and out == "" and "unexpected response shape" in err


def test_a_bad_config_or_repo_is_refused(serve, config, tmp_path, capsys):
    replay = serve()
    bad = tmp_path / "bad.json"
    for contents in ("{}", '{"token": ""}', "[]", "not json"):
        bad.write_text(contents)
        assert tap.run(command(replay, bad)) == 1
    assert tap.run(command(replay, tmp_path / "missing.json")) == 1
    assert tap.run(["--config", str(config), "--repo", "../etc/passwd", "--api-url", replay.base]) == 1
    assert capsys.readouterr().out == "" and replay.requests == []
