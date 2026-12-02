"""The live viewer page (`clients/viewer/`), served beside the
API by `loom.api.app.create_app`'s own opt-in `StaticFiles` mount
(`viewer_dir`: the API is headless by
default, so `/viewer` exists only when a caller names a directory -- never
inferred from the repo layout). Fast, in-process `TestClient` coverage of
the serving mechanics, the opt-in itself, and the Host-header gate;
`tests/test_api_viewer_e2e.py` drives the page's actual DoD (a live cycle,
the approve/reject round trip) against a real `python -m loom.api --viewer`
process.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loom.api import create_app
from loom.contracts import Bundle

from .support import client, make_bundle, storage, signed_app, SignedInClient

_VIEWER_DIR = Path(__file__).resolve().parents[1] / "clients" / "viewer"


def _bundle() -> Bundle:
    return make_bundle("viewer-test-agent")


@pytest.fixture
def bundle() -> Bundle:
    return _bundle()


# `client` is the default app: no `viewer_dir` given, exactly `python -m loom.api`
# with no `--viewer` flag.
@pytest.fixture
def viewer_client(bundle, storage):
    app = signed_app(bundle, storage, viewer_dir=_VIEWER_DIR)
    with SignedInClient(app, base_url="http://127.0.0.1") as c:
        yield c


def test_default_app_has_no_viewer_route(client):
    # The opt-in itself (governor ruling): a bundle/host that never named a
    # viewer directory gets a headless API, not a route that happens to work
    # from a source checkout and 404 everywhere else.
    resp = client.get("/viewer/")
    assert resp.status_code == 404


def test_viewer_index_served_with_dir(viewer_client):
    resp = viewer_client.get("/viewer/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "<title>Loom viewer</title>" in resp.text
    # The page's own JS/CSS, referenced relative to this same mount -- both
    # must actually resolve, not just the index document.
    assert 'src="app.js"' in resp.text
    assert 'href="style.css"' in resp.text


def test_viewer_static_assets_resolve(viewer_client):
    js = viewer_client.get("/viewer/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    css = viewer_client.get("/viewer/style.css")
    assert css.status_code == 200
    assert "css" in css.headers["content-type"]


def _js_code(client) -> str:
    """`app.js`'s executable lines, comments stripped -- so a static check
    below pins what the code actually reads/renders, not prose explaining
    why (this file, and app.js's own header, both say "prompt" and
    "objectives" in comments)."""
    lines = client.get("/viewer/app.js").text.splitlines()
    return "\n".join(line for line in lines if not line.strip().startswith("//"))


def test_viewer_js_model_call_fields(viewer_client):
    # The model_call event now carries `prompt`/`answer` when
    # `audit.transcripts` kept one for that call (`loom.api.stream`'s own
    # wire shape) -- this page renders them straight from `data.prompt`/
    # `data.answer`, nothing guessed, and collapsibly (a <details> element,
    # the same idiom already used for a capability's params_schema): a long
    # prompt must not land in the feed as an unclosable wall of text.
    code = _js_code(viewer_client)
    assert "data.prompt" in code
    assert "data.answer" in code
    assert 'createElement("details")' in code  # collapsible, not a wall of text


def test_viewer_css_wraps_transcript(viewer_client):
    # A transcript `<pre>` under plain
    # `white-space: pre` let one escaped-newline-heavy message stretch the
    # whole page to ~15,000px (a message's own real newlines turn into
    # literal `\n` once stringified, so the "line" never breaks). The
    # `.transcript-text` rule must wrap (`pre-wrap` + a wrap-anywhere rule)
    # and cap its own growth with a scrollbar -- never regress to a plain
    # `pre` with no wrapping. Checked against the specific rule, not just
    # "pre-wrap appears somewhere" (`.field-value` already uses it elsewhere).
    css = viewer_client.get("/viewer/style.css").text
    match = re.search(r"\.transcript-text\s*\{([^}]*)\}", css, re.DOTALL)
    assert match, "no .transcript-text rule in style.css"
    rule = match.group(1)
    assert "white-space: pre-wrap" in rule
    assert "overflow-wrap: anywhere" in rule or "word-break: break-word" in rule
    # The scrollable cap lives on the block wrapping one or more
    # `.transcript-text` elements (the whole prompt's message list, or the
    # single answer block), not per-message -- "each block" never grows the
    # page even with many/long messages inside one collapsed section.
    block_match = re.search(r"\.transcript-block\s*\{([^}]*)\}", css, re.DOTALL)
    assert block_match, "no .transcript-block rule in style.css"
    block_rule = block_match.group(1)
    assert "max-height" in block_rule
    assert "overflow-y: auto" in block_rule or "overflow: auto" in block_rule


def test_viewer_js_renders_definition(viewer_client):
    # The page must render `/definition` itself
    # -- objectives, measures, sources, capabilities, inference
    # (src/loom/api/definition.py's own view classes) -- not just the
    # name/revision the header already showed. One assertion group per
    # section, on the actual field names those views carry; a section that
    # regresses to a stub (or back to name/revision only) fails here.
    code = _js_code(viewer_client)

    assert "def.objectives" in code
    assert "o.condition" in code
    assert "o.terminal" in code
    assert "o.deadline" in code

    assert "def.measures" in code
    assert "m.aggregation" in code
    assert "m.field" in code
    assert "m.filter" in code
    assert "m.window" in code

    assert "def.sources" in code
    assert "s.transport" in code
    assert "s.auth_type" in code

    assert "def.capabilities" in code
    assert "c.method" in code
    assert "c.risk" in code
    assert "c.approval" in code
    assert "c.params_schema" in code  # collapsible, never inlined (SCOPE: not a dump)

    assert "def.inference" in code
    assert "inference.provider" in code
    assert "inference.model" in code


def test_viewer_refuses_foreign_host(storage):
    # The loopback posture (docs/instructions/security-model.md) must not
    # weaken for the new mount: the same `TrustedHostMiddleware` instance
    # wraps the whole app, mounted routes included.
    app = signed_app(_bundle(), storage, viewer_dir=_VIEWER_DIR)
    client = SignedInClient(app, base_url="http://evil.example")
    resp = client.get("/viewer/")
    assert resp.status_code == 400
    assert resp.text == "Invalid host header"


def test_viewer_accepts_the_loopback_host(viewer_client):
    resp = viewer_client.get("/viewer/index.html")
    assert resp.status_code == 200
