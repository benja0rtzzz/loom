// Loom live viewer — a plain client of the Agent API's own
// routes (DESIGN.md §12): GET /definition (what the agent IS: objectives,
// measures, sources, capabilities, inference -- rendered first, at the top
// of the page, before anything it DOES), WS /stream (the live cycle feed,
// grouped by the `cycle` field every event carries), GET
// /proposals and POST /proposals/{id}/approve|reject (the uniform lifecycle
// surface). Same-origin fetches/WS only — the page is served
// beside the API (`loom.api.app.create_app`), so it never needs CORS and
// the loopback Host-header gate already protects it. Calls carry the token in the URL fragment.
//
// Deliberately renders only the fields the wire shape actually carries --
// `/definition`'s own view classes (`loom.api.definition`), never a guess at
// a field name. `model_call`'s `gen_ai.client.operation.duration` (seconds;
// ADR 0013 §3) displays as rounded milliseconds -- raw float seconds read
// as noise at a glance. `data.prompt`/`data.answer` (ADR 0013 §8) are gated
// entirely server-side (`audit.transcripts`), so this file does not re-derive
// when they exist, only whether this event happens to carry them --
// collapsible, and rendered as real text per message (role label + content),
// never a JSON dump: stringifying a message escapes its own newlines into
// literal `\n`, which once stretched the page to ~15,000px (round 3 finding).
(function () {
  "use strict";

  // The caller's bearer token, from the URL fragment (`/viewer/#token=...`): a fragment is never sent.
  const TOKEN = new URLSearchParams(location.hash.slice(1)).get("token");
  // Every API call goes through here, sending the token as a bearer header.
  const api = (path, init = {}) =>
    fetch(path, { ...init, headers: { Authorization: "Bearer " + TOKEN, ...init.headers } });

  // Bounds the feed's DOM growth for a long-running demo -- oldest cycle
  // cards are dropped, never the events inside a still-visible one.
  const MAX_CYCLES = 20;
  const PENDING_POLL_MS = 2000;
  const RECONNECT_DELAY_MS = 2000;

  const el = {
    name: document.getElementById("agent-name"),
    revision: document.getElementById("agent-revision"),
    status: document.getElementById("conn-status"),
    definitionBody: document.getElementById("definition-body"),
    pendingList: document.getElementById("pending-list"),
    cycles: document.getElementById("cycles"),
  };

  function setStatus(text, cls) {
    el.status.textContent = text;
    el.status.className = "status " + cls;
  }

  function node(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }

  function emptyNote(text) {
    return node("p", "def-empty", text);
  }

  // --- /definition: orientation, not a params_schema dump ----

  function renderObjectives(objectives) {
    const entries = Object.entries(objectives || {});
    if (entries.length === 0) return emptyNote("no objectives declared");
    const list = node("ul", "def-objectives");
    for (const [label, o] of entries) {
      const li = node("li");
      li.append(node("span", "def-objective-label", label));
      li.append(node("span", "def-objective-condition", o.condition));
      if (o.terminal) li.append(node("span", "badge badge-terminal", "terminal"));
      if (o.deadline) li.append(node("span", "badge badge-deadline", "deadline " + o.deadline));
      list.append(li);
    }
    return list;
  }

  function renderMeasures(measures) {
    const entries = Object.entries(measures || {});
    if (entries.length === 0) return emptyNote("no measures declared");
    const list = node("ul", "def-measures");
    for (const [name, m] of entries) {
      const parts = [name + ": " + m.aggregation];
      if (m.field) parts.push("field " + m.field);
      if (m.filter) parts.push("filter " + m.filter);
      if (m.window) parts.push("window " + m.window);
      list.append(node("li", null, parts.join("  ·  ")));
    }
    return list;
  }

  function renderSources(sources) {
    if (!sources || sources.length === 0) return emptyNote("no sources declared");
    const list = node("ul", "def-sources");
    for (const s of sources) {
      list.append(node("li", null, s.name + "  (" + (s.transport || "push") + ", " + s.auth_type + ")"));
    }
    return list;
  }

  function renderCapabilities(capabilities) {
    if (!capabilities || capabilities.length === 0) return emptyNote("no capabilities declared");
    const list = node("ul", "def-capabilities");
    for (const c of capabilities) {
      const li = node("li");
      li.append(node("span", "def-capability-method", c.method));
      // Risk (outline) and approval (filled) are different badge SHAPES, not
      // just different colors -- some risk/approval value pairs land on the
      // same hue (mutating/human both amber), so shape is what keeps the two
      // categories visually distinct in every case.
      li.append(node("span", "badge badge-risk risk-" + c.risk, c.risk));
      li.append(node("span", "badge badge-approval approval-" + c.approval, c.approval));
      if (c.params_schema) {
        const details = node("details", "def-schema");
        details.append(node("summary", null, "params schema"));
        details.append(node("pre", null, JSON.stringify(c.params_schema, null, 2)));
        li.append(details);
      }
      list.append(li);
    }
    return list;
  }

  function renderInference(inference) {
    if (!inference) return emptyNote("no inference configured");
    return node("p", "def-inference", inference.provider + " / " + inference.model);
  }

  function renderDefinition(def) {
    el.definitionBody.innerHTML = "";
    const section = (title, body) => {
      el.definitionBody.append(node("h3", "def-heading", title), body);
    };
    section("Objectives", renderObjectives(def.objectives));
    section("Measures", renderMeasures(def.measures));
    section("Sources", renderSources(def.sources));
    section("Capabilities", renderCapabilities(def.capabilities));
    section("Inference", renderInference(def.inference));
  }

  async function loadDefinition() {
    try {
      const resp = await api("/definition");
      if (!resp.ok) return;
      const def = await resp.json();
      el.name.textContent = def.name;
      el.revision.textContent = "rev " + def.revision;
      renderDefinition(def);
    } catch (err) {
      // A failed fetch here must not stop the feed or the approval panel
      // below from working -- the loading placeholder just stays put.
    }
  }

  function fieldRow(label, value) {
    const row = document.createElement("div");
    row.className = "field";
    const k = document.createElement("span");
    k.className = "field-key";
    k.textContent = label;
    const v = document.createElement("span");
    v.className = "field-value";
    v.textContent = typeof value === "string" ? value : JSON.stringify(value);
    row.append(k, v);
    return row;
  }

  // A rendered body collapsed behind <summary>, same idiom already used for
  // a capability's params_schema below -- never a wall of text the feed
  // can't scroll past.
  function collapsibleField(label, bodyNode) {
    const details = document.createElement("details");
    details.className = "def-schema";
    details.append(node("summary", null, label), bodyNode);
    return details;
  }

  // One prompt message: its role as a small label, its content as real text
  // -- never `JSON.stringify`d (stringifying a
  // message turns its own real newlines into literal `\n` escapes, so the
  // whole message reads as one unbroken line that stretched the page to
  // ~15,000px). `.transcript-text`'s `white-space: pre-wrap` renders this
  // string's actual newlines as real line breaks and wraps long runs with no
  // whitespace to break at (`overflow-wrap: anywhere`, style.css).
  function renderPromptMessage(message) {
    const row = document.createElement("div");
    row.className = "transcript-message";
    row.append(node("span", "transcript-role", String(message.role)));
    row.append(node("pre", "transcript-text", String(message.content)));
    return row;
  }

  // The full message list, each message its own block -- not one JSON dump
  // of the array (same finding as above). Height-capped with its own
  // scrollbar (`.transcript-block`, style.css) so a long prompt never grows
  // the page, only this one collapsed section.
  function renderPrompt(prompt) {
    const block = document.createElement("div");
    block.className = "transcript-block";
    for (const message of prompt) {
      block.append(renderPromptMessage(message));
    }
    return block;
  }

  // The raw completion text -- usually itself a compact, single-line JSON
  // emission. Pretty-printed when it parses, so its own structure gets real
  // line breaks too (`JSON.stringify(..., null, 2)`'s indentation is real
  // newlines, unlike a stringified string field's escaped ones); shown
  // verbatim otherwise. Either way `.transcript-text` wraps it.
  function renderAnswer(answer) {
    let text = answer;
    try {
      text = JSON.stringify(JSON.parse(answer), null, 2);
    } catch (err) {
      // Not JSON (or not a string) -- render the raw text as-is.
    }
    const block = document.createElement("div");
    block.className = "transcript-block";
    block.append(node("pre", "transcript-text", text));
    return block;
  }

  function renderEventBody(kind, data) {
    const body = document.createElement("div");
    body.className = "event-body";
    const show = (label, key) => {
      if (data[key] !== undefined && data[key] !== null) body.append(fieldRow(label, data[key]));
    };
    if (kind === "observation") {
      show("source", "source");
      show("type", "type");
      show("timestamp", "timestamp");
    } else if (kind === "status") {
      show("objective", "objective");
      show("status", "status");
      show("lifecycle", "lifecycle");
    } else if (kind === "model_call") {
      show("outcome", "outcome");
      show("request model", "gen_ai.request.model");
      show("response model", "gen_ai.response.model");
      show("input tokens", "gen_ai.usage.input_tokens");
      show("output tokens", "gen_ai.usage.output_tokens");
      // The field is seconds (OTel's unit); this page shows
      // milliseconds, rounded -- raw float seconds read as noise at a glance.
      const duration = data["gen_ai.client.operation.duration"];
      if (duration !== undefined && duration !== null) {
        body.append(fieldRow("duration (ms)", Math.round(duration * 1000)));
      }
      // Only present when `audit.transcripts` kept one for this call
      // (ADR 0013 §8) -- rendered straight from these two wire fields.
      if (data.prompt !== undefined && data.prompt !== null) {
        body.append(collapsibleField("prompt", renderPrompt(data.prompt)));
      }
      if (data.answer !== undefined && data.answer !== null) {
        body.append(collapsibleField("answer", renderAnswer(data.answer)));
      }
    } else if (kind === "proposal") {
      show("proposal", "proposal_id");
      show("method", "method");
      show("params", "params");
      show("rationale", "rationale");
    } else if (kind === "gate") {
      show("proposal", "proposal_id");
      show("stage", "checkpoint_stage");
      show("outcome", "outcome");
    } else {
      show("data", "kind");
    }
    return body;
  }

  function cycleCard(cycleKey, cycleId) {
    const card = document.createElement("article");
    card.className = "cycle-card";
    card.dataset.cycle = cycleKey;
    const h = document.createElement("h3");
    h.textContent = cycleId ? "cycle " + cycleId : "(no cycle)";
    const events = document.createElement("div");
    events.className = "cycle-events";
    card.append(h, events);
    return card;
  }

  function getOrCreateCycleCard(cycleId) {
    const key = cycleId == null ? "__none__" : String(cycleId);
    let card = el.cycles.querySelector('[data-cycle="' + CSS.escape(key) + '"]');
    if (card) return card;
    card = cycleCard(key, cycleId);
    el.cycles.prepend(card); // newest cycle on top
    while (el.cycles.children.length > MAX_CYCLES) {
      el.cycles.removeChild(el.cycles.lastChild);
    }
    return card;
  }

  function appendEvent(kind, data) {
    const card = getOrCreateCycleCard(data.cycle);
    const row = document.createElement("div");
    row.className = "event event-" + kind;
    const label = document.createElement("span");
    label.className = "event-kind";
    label.textContent = kind;
    row.append(label, renderEventBody(kind, data));
    card.querySelector(".cycle-events").append(row); // oldest-to-newest within a cycle
  }

  function pendingItem(p) {
    const li = document.createElement("li");
    li.className = "pending-item";
    li.append(fieldRow("method", p.method));
    li.append(fieldRow("params", p.params));
    li.append(fieldRow("rationale", p.rationale));
    if (p.reason) li.append(fieldRow("reason", p.reason));

    const actions = document.createElement("div");
    actions.className = "actions";
    const approve = document.createElement("button");
    approve.type = "button";
    approve.textContent = "Approve";
    approve.className = "approve";
    approve.addEventListener("click", () => release(p.proposal_id, "approve", li));
    const reject = document.createElement("button");
    reject.type = "button";
    reject.textContent = "Reject";
    reject.className = "reject";
    reject.addEventListener("click", () => release(p.proposal_id, "reject", li));
    actions.append(approve, reject);
    li.append(actions);
    return li;
  }

  async function refreshPending() {
    let proposals;
    try {
      const resp = await api("/proposals");
      if (!resp.ok) return;
      proposals = await resp.json();
    } catch (err) {
      return; // transient; the next poll tick tries again
    }
    el.pendingList.innerHTML = "";
    if (proposals.length === 0) {
      const li = document.createElement("li");
      li.className = "empty";
      li.textContent = "nothing parked";
      el.pendingList.append(li);
      return;
    }
    for (const p of proposals) {
      el.pendingList.append(pendingItem(p));
    }
  }

  async function release(proposalId, action, li) {
    const buttons = li.querySelectorAll("button");
    buttons.forEach((b) => (b.disabled = true));
    try {
      const resp = await api(
        "/proposals/" + encodeURIComponent(proposalId) + "/" + action,
        { method: "POST" }
      );
      if (!resp.ok) {
        const detail = await resp.text();
        li.append(fieldRow("error", detail));
        buttons.forEach((b) => (b.disabled = false));
        return;
      }
    } catch (err) {
      li.append(fieldRow("error", String(err)));
      buttons.forEach((b) => (b.disabled = false));
      return;
    }
    // The gate event this release writes streams over the WS connection too
    // (it never bypasses the ledger) -- refreshing here just removes the
    // resolved proposal from this panel without waiting for the next poll.
    refreshPending();
  }

  function connectStream() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(proto + "//" + location.host + "/stream", ["loom.bearer", TOKEN]);
    ws.addEventListener("open", () => setStatus("live", "status-live"));
    ws.addEventListener("message", (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (err) {
        return;
      }
      appendEvent(msg.kind, msg.data);
      if (msg.kind === "gate" || msg.kind === "proposal") refreshPending();
    });
    ws.addEventListener("close", () => {
      setStatus("reconnecting…", "status-connecting");
      setTimeout(connectStream, RECONNECT_DELAY_MS);
    });
    ws.addEventListener("error", () => ws.close());
  }

  if (!TOKEN) return setStatus("no token: run `python -m loom.api.tokens issue <bundle> <caller-id>`, open /viewer/#token=<token>", "status-connecting");
  loadDefinition();
  refreshPending();
  setInterval(refreshPending, PENDING_POLL_MS);
  connectStream();
})();
