"""C10 page logic under Node, with a minimal fake DOM (no browser needed).

Renders each page module against canned API answers and checks what a person
would see: the list and its paging, the Grid/Sequence toggle and its memory, the
timeline pieces, delete (409 explained, then 204 back to the list), the list
restored from memory on "back" without the deleted visit, the plates numbers,
the settings status, and the router. The real-browser versions of these checks
are in ``test_c10_browser.py``; this file keeps the page logic covered where
Chromium is not installed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from protect_visits.web.app import STATIC_DIR

NODE = shutil.which("node")

FAKE_DOM = r"""// Minimal fake DOM to smoke-test the page modules under Node.
class Node_ {
  constructor() {
    this.childNodes = [];
    this.parentNode = null;
    this._listeners = {};
  }
  get firstChild() {
    return this.childNodes[0] || null;
  }
  append(...nodes) {
    for (const n of nodes) {
      const node = typeof n === "string" ? new Text_(n) : n;
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  appendChild(n) {
    this.append(n);
    return n;
  }
  removeChild(n) {
    const i = this.childNodes.indexOf(n);
    if (i >= 0) this.childNodes.splice(i, 1);
    n.parentNode = null;
    return n;
  }
  addEventListener(type, fn, opts) {
    (this._listeners[type] ||= []).push({ fn, once: opts && opts.once });
  }
  removeEventListener(type, fn) {
    this._listeners[type] = (this._listeners[type] || []).filter((l) => l.fn !== fn);
  }
  dispatch(type, extra = {}) {
    const ev = {
      type,
      target: this,
      defaultPrevented: false,
      button: 0,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...extra,
    };
    for (const l of [...(this._listeners[type] || [])]) {
      l.fn(ev);
      if (l.once) this.removeEventListener(type, l.fn);
    }
    return ev;
  }
  get textContent() {
    return this.childNodes.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this.childNodes = [];
    if (v !== "") this.append(new Text_(String(v)));
  }
}
class Text_ extends Node_ {
  constructor(t) {
    super();
    this.data = t;
  }
  get textContent() {
    return this.data;
  }
}
class Element_ extends Node_ {
  constructor(tag) {
    super();
    this.tagName = tag.toUpperCase();
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.className = "";
    if (tag === "select") {
      this.value = "";
    }
    if (tag === "video") {
      this.paused = true;
      this.ended = false;
      this.currentTime = 0;
      this.readyState = 0;
      this.duration = NaN;
    }
    if (tag === "dialog") {
      this.open = false;
    }
  }
  setAttribute(n, v) {
    if (n === "style") throw new Error("style attr");
    this.attributes[n] = String(v);
    if (n === "id") this.id = v;
    if (n === "src") this._src = v;
  }
  getAttribute(n) {
    if (n === "src") return this._src ?? null;
    return n in this.attributes ? this.attributes[n] : null;
  }
  removeAttribute(n) {
    delete this.attributes[n];
    if (n === "src") this._src = null;
  }
  hasAttribute(n) {
    return n in this.attributes;
  }
  set src(v) {
    this._src = v;
  }
  get src() {
    return this._src;
  }
  get options() {
    return this.childNodes.filter((c) => c.tagName === "OPTION");
  }
  closest() {
    return null;
  }
  getBoundingClientRect() {
    return { top: 99999, left: 0, width: 100, height: 10 };
  }
  scrollIntoView() {}
  pause() {
    this.paused = true;
  }
  play() {
    this.paused = false;
    return Promise.resolve();
  }
  load() {}
  showModal() {
    this.open = true;
  }
  close() {
    this.open = false;
    this.dispatch("close");
  }
  *walk() {
    yield this;
    for (const c of this.childNodes) if (c instanceof Element_) yield* c.walk();
  }
  querySelectorAll(sel) {
    const out = [];
    for (const el of this.walk()) {
      if (el !== this && matches(el, sel)) out.push(el);
    }
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}
function matches(el, sel) {
  if (sel.startsWith("#")) return el.id === sel.slice(1);
  if (sel.startsWith(".")) return (el.className || "").split(/\s+/).includes(sel.slice(1));
  if (sel.includes(" ")) {
    const last = sel.split(" ").pop();
    return matches(el, last);
  }
  return el.tagName === sel.toUpperCase();
}
export function install(routes) {
  const main = new Element_("main");
  main.id = "main";
  const toast = new Element_("div");
  toast.id = "toast";
  const body = new Element_("body");
  body.append(main, toast);
  const store = {};
  const g = globalThis;
  g.Node = Node_;
  g.Element = Element_;
  g.document = {
    title: "",
    createElement: (t) => new Element_(t),
    createTextNode: (t) => new Text_(t),
    getElementById: (id) => [...body.walk()].find((e) => e.id === id) || null,
    querySelectorAll: (s) => body.querySelectorAll(s),
    addEventListener: () => {},
  };
  g.history_ = [];
  const loc = new URL("http://127.0.0.1:8000/");
  const hist = {
    state: null,
    back() {
      hist.backCalls = (hist.backCalls || 0) + 1;
    },
    pushState(s, _t, p) {
      hist.state = s;
      loc.href = new URL(p, loc).href;
    },
    replaceState(s, _t, p) {
      hist.state = s;
      loc.href = new URL(p, loc).href;
    },
  };
  g.window = {
    location: loc,
    history: hist,
    innerHeight: 740,
    scrollY: 0,
    scrollTo() {},
    addEventListener() {},
    localStorage: {
      getItem: (k) => store[k] ?? null,
      setItem: (k, v) => {
        store[k] = String(v);
      },
    },
    confirm: () => true,
  };
  Object.defineProperty(g, "navigator", {
    configurable: true,
    value: {
      serviceWorker: {
        ready: Promise.resolve({ pushManager: { getSubscription: async () => null } }),
        register: async () => ({}),
      },
    },
  });
  g.window.PushManager = function () {};
  g.window.Notification = { permission: "default" };
  g.Notification = g.window.Notification;
  g.fetchLog = [];
  g.fetch = async (path, init = {}) => {
    g.fetchLog.push([init.method || "GET", path, init.body]);
    const r = routes(path, init);
    const status = r.status ?? 200;
    return {
      status,
      ok: status >= 200 && status < 300,
      headers: { get: () => "application/json" },
      json: async () => r.body,
    };
  };
  return { main, body, store, hist };
}
export function text(el) {
  return el.textContent;
}
"""

SMOKE = r"""import assert from "node:assert/strict";
import { install } from "./fakedom.mjs";
import { pathToFileURL } from "node:url";
const S = pathToFileURL(process.env.PV_STATIC_DIR).href + "/js";
const visit = (i, extra = {}) => ({
  id: `01JV${String(i).padStart(4, "0")}`,
  state: "ready",
  start: "2026-12-17T14:00:00Z",
  end: "2026-12-17T14:03:38Z",
  duration_seconds: 218,
  capped: false,
  cameras: [{ key: "gate", name: "Gate" }],
  plates: ["ABC123"],
  plate_count: 1,
  poster_url: `/media/x${i}/poster.jpg`,
  error: null,
  ...extra,
});
const detail = {
  ...visit(1, { replayed: true }),
  cameras: [
    {
      key: "gate",
      name: "Gate",
      plate_direction: "outgoing",
      has_clip: true,
      clip_start: null,
      clip_end: null,
      error: null,
    },
    {
      key: "porch",
      name: "Porch",
      plate_direction: "unknown",
      has_clip: false,
      clip_start: null,
      clip_end: null,
      error: "export refused",
    },
  ],
  opened_at: "2026-12-17T14:00:00Z",
  closed_at: "2026-12-17T14:04:00Z",
  detections: [
    {
      event_id: "e1",
      camera_key: "gate",
      camera_name: "Gate",
      types: ["vehicle"],
      start: "2026-12-17T14:00:00Z",
      end: "2026-12-17T14:00:08Z",
    },
  ],
  plate_reads: [
    {
      plate: "ABC123",
      raw: "abc-123",
      camera_key: "gate",
      camera_name: "Gate",
      event_id: "e1",
      at: "2026-12-17T14:00:02Z",
      confidence: 87,
      matched_name: "UPS",
      direction_hint: "outgoing",
    },
  ],
  window: { start: "2026-12-17T13:59:55Z", end: "2026-12-17T14:03:43Z" },
  sequence_plan: [],
  outputs: {
    grid: "/media/01JV0001/grid.mp4",
    sequence: "/media/01JV0001/sequence.mp4",
    poster: "/media/01JV0001/poster.jpg",
  },
  rendered_at: "2026-12-17T14:06:00Z",
  app_version: "0.1.0",
};
let deleteStatus = 204;
const { main, store, hist } = install((path, init) => {
  if (path.startsWith("/api/visits?")) {
    const before = new URLSearchParams(path.split("?")[1]).get("before");
    if (!before)
      return {
        body: {
          visits: Array.from({ length: 30 }, (_, i) => visit(40 - i)),
          next_before: "01JV0011",
        },
      };
    return {
      body: {
        visits: [
          visit(10, { replayed: true }),
          visit(9, { state: "failed", error: "boom", poster_url: null }),
        ],
        next_before: null,
      },
    };
  }
  if (path.startsWith("/api/stats/plates"))
    return {
      body: {
        days: 30,
        since: "",
        until: "",
        visits: { total: 33, with_plate: 12, share: 12 / 33 },
        cameras: [
          {
            key: "gate",
            name: "Gate",
            plate_direction: "outgoing",
            vehicle_detections: 66,
            with_plate: 12,
            share: 12 / 66,
          },
        ],
        top_plates: [
          { plate: "ABC123", visits: 12, reads: 12, last_seen: "2026-12-17T14:00:00Z" },
        ],
        repeat_plates: [
          {
            plate: "ABC123",
            visits: 12,
            consistent_visits: 0,
            visit_share: 0,
            reads: 24,
            same_reads: 12,
            read_share: 0.5,
            raw_variants: [{ raw: "abc-123", count: 12 }],
          },
        ],
      },
    };
  if (path === "/api/visits/01JV0001" && (init.method || "GET") === "GET")
    return { body: detail };
  if (path === "/api/visits/01JV0001")
    return deleteStatus === 204
      ? { status: 204, body: null }
      : { status: deleteStatus, body: { detail: "visit is rendering" } };
  if (path === "/api/visits/NOPE") return { status: 404, body: { detail: "visit not found" } };
  throw new Error("unexpected " + path);
});
const ctx = (params = {}, q = "") => ({
  params,
  query: new URLSearchParams(q),
  setTitle: (t) => (document.title = t),
  navigate: (p, o) => {
    ctx.navs.push([p, o]);
  },
  isCurrent: () => true,
  popped: false,
});
ctx.navs = [];
const visits = await import(`${S}/pages/visits.js`);
let cleanup = await visits.render(main, ctx());
await new Promise((r) => setTimeout(r, 10));
let cards = main.querySelectorAll(".card");
assert.equal(cards.length, 30);
assert.match(main.textContent, /4 min/);
main.querySelector("#load-more").dispatch("click");
await new Promise((r) => setTimeout(r, 10));
cards = main.querySelectorAll(".card");
assert.equal(cards.length, 32);
assert.match(main.textContent, /Failed/);
assert.match(main.textContent, /That's all the visits/);
// C12: a replayed visit carries a "Replay" badge; the others do not
assert.equal(main.querySelectorAll(".badge-replay").length, 1);
assert.equal(main.querySelectorAll(".badge-replay")[0].textContent, "Replay");
const sel = main.querySelector("select");
assert.deepEqual(
  sel.options.map((o) => o.textContent),
  ["All cameras", "Gate"],
);
cleanup();
main.childNodes = [];
// back from a visit: the list comes back from memory, without a deleted visit
visits.forgetVisit("01JV0040");
const before = fetchLog.length;
cleanup = await visits.render(main, { ...ctx(), popped: true });
assert.equal(main.querySelectorAll(".card").length, 31);
assert.equal(
  fetchLog.filter((f) => f[1].startsWith("/api/visits?")).length,
  fetchLog.slice(0, before).filter((f) => f[1].startsWith("/api/visits?")).length,
);
cleanup();
main.childNodes = [];

const visitPage = await import(`${S}/pages/visit.js`);
cleanup = await visitPage.render(main, ctx({ id: "01JV0001" }));
const video = main.querySelector("video");
assert.equal(video.getAttribute("src"), "/media/01JV0001/grid.mp4");
const seqBtn = main.querySelectorAll("button").find((b) => b.dataset.mode === "sequence");
seqBtn.dispatch("click");
assert.equal(video.getAttribute("src"), "/media/01JV0001/sequence.mp4");
assert.equal(store["pv.videoMode"], "sequence");
assert.equal(main.querySelectorAll(".badge-replay").length, 1);
assert.match(main.textContent, /ABC123/);
assert.match(main.textContent, /read as “abc-123”/);
assert.match(main.textContent, /export refused/);
assert.equal(main.querySelectorAll(".tl-bar").length, 1);
assert.equal(main.querySelectorAll(".tl-marker").length, 1);
// timeline click seeks (grid would; sequence plan empty -> no seek)
main.querySelector(".tl-bar").dispatch("click");
// delete: 409 then 204
deleteStatus = 409;
main.querySelector("#delete-visit").dispatch("click");
assert.equal(main.querySelector("#delete-dialog").open, true);
main.querySelector("#confirm-delete").dispatch("click");
await new Promise((r) => setTimeout(r, 10));
assert.match(main.querySelector("#delete-dialog").textContent, /still being processed/);
deleteStatus = 204;
main.querySelector("#confirm-delete").dispatch("click");
await new Promise((r) => setTimeout(r, 10));
assert.equal(main.querySelector("#delete-dialog").open, false);
assert.deepEqual(ctx.navs.at(-1), ["/", { replace: true }]);
cleanup();
main.childNodes = [];
// stored mode is used next time
cleanup = await visitPage.render(main, ctx({ id: "01JV0001" }));
assert.equal(main.querySelector("video").getAttribute("src"), "/media/01JV0001/sequence.mp4");
main.childNodes = [];
await visitPage.render(main, ctx({ id: "NOPE" }));
assert.match(main.textContent, /Visit not found/);
main.childNodes = [];

const plates = await import(`${S}/pages/plates.js`);
await plates.render(main, ctx());
assert.equal(main.querySelector("#stat-visits").textContent, "33Visits");
assert.match(main.textContent, /36%/);
assert.match(main.textContent, /0 of 12/);
main.childNodes = [];

const settings = await import(`${S}/pages/settings.js`);
await settings.render(main, ctx());
assert.match(main.querySelector("#push-status").textContent, /off/);
assert.equal(main.querySelector("#push-enable").hidden, false);
// the router renders the page for the address
window.location.href = "http://127.0.0.1:8000/plates";
await import(`${S}/app.js`);
await new Promise((r) => setTimeout(r, 20));
assert.match(document.getElementById("main").textContent, /Plate reliability/);
assert.equal(document.title, "Plates · Protect Visits");
console.log("smoke ok");
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_pages_render_under_a_fake_dom(tmp_path: Path) -> None:
    assert NODE is not None
    (tmp_path / "fakedom.mjs").write_text(FAKE_DOM, encoding="utf-8")
    (tmp_path / "smoke.mjs").write_text(SMOKE, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "smoke.mjs")],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        env={**os.environ, "PV_STATIC_DIR": str(STATIC_DIR)},
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "smoke ok" in result.stdout


REPLAY_SMOKE = r"""import assert from "node:assert/strict";
import { install } from "./fakedom.mjs";
import { pathToFileURL } from "node:url";
const S = pathToFileURL(process.env.PV_STATIC_DIR).href + "/js";
const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms));
async function until(check, what) {
  for (let i = 0; i < 300; i += 1) {
    if (check()) return;
    await tick(10);
  }
  throw new Error("timed out waiting for " + what);
}
const info = {
  timezone: "America/New_York",
  max_hours: 6,
  cameras: [
    { key: "gate", name: "Gate" },
    { key: "driveway", name: "Driveway" },
    { key: "circle", name: "Circle" },
    { key: "porch", name: "Porch" },
    { key: "garage", name: "Garage" },
  ],
};
const detections = [
  {
    camera_key: "gate",
    start: "2026-12-16T19:05:00.000000Z",
    local_start: "2026-12-16 14:05:00",
    types: ["vehicle"],
    event_id: "ev-1",
  },
  {
    camera_key: "driveway",
    start: "2026-12-16T19:05:06.000000Z",
    local_start: "2026-12-16 14:05:06",
    types: ["vehicle", "licensePlate"],
    event_id: "ev-2",
  },
];
const window_ = { from: "2026-12-16T19:00:00.000000Z", to: "2026-12-16T19:30:00.000000Z" };
const answer = (dry) => ({
  dry_run: dry,
  fed: dry ? 0 : 2,
  skipped: 1,
  timezone: "America/New_York",
  detections,
  window: window_,
});
const visit = (id, start, extra = {}) => ({
  id, state: "ready", start, end: start, duration_seconds: 218, capped: false, replayed: true,
  cameras: [{ key: "gate", name: "Gate" }, { key: "driveway", name: "Driveway" }],
  plates: [], plate_count: 0, poster_url: null, error: null, ...extra,
});
let replayFailure = null;
let nothingNew = false;
let posted = false;
let polls = 0;
const posts = [];
const pages = [];
const { main } = install((path, init) => {
  const method = init.method || "GET";
  if (path === "/api/replay" && method === "GET") return { body: info };
  if (path === "/api/replay" && method === "POST") {
    const body = JSON.parse(init.body);
    posts.push(body);
    if (replayFailure) return replayFailure;
    if (nothingNew) {
      return { body: { ...answer(body.dry_run), fed: 0, skipped: 3, detections: [] } };
    }
    if (!body.dry_run) posted = true;
    return { body: answer(body.dry_run) };
  }
  if (path.startsWith("/api/visits?")) {
    const before = new URLSearchParams(path.split("?")[1]).get("before");
    pages.push(before);
    if (!before) {
      polls += 1;
      // a live visit newer than the window, then the next page
      const newer = visit("01JNEWER", "2026-12-17T10:00:00Z", { replayed: false });
      return { body: { visits: [newer], next_before: "01JNEWER" } };
    }
    const visits = posted && polls >= 2
      ? [
          visit("01JREPLAYED", "2026-12-16T19:05:00.000000Z"),
          visit("01JLIVEIN", "2026-12-16T19:10:00Z", { replayed: false }),
          visit("01JOLDREPLAY", "2026-12-15T19:05:00Z"),
        ]
      : [visit("01JOLDREPLAY", "2026-12-15T19:05:00Z")];
    return { body: { visits, next_before: "01JOLDREPLAY" } };
  }
  throw new Error("unexpected " + method + " " + path);
});
const ctx = {
  params: {},
  query: new URLSearchParams(""),
  setTitle: (t) => (document.title = t),
  navigate: () => {},
  isCurrent: () => true,
  popped: false,
};
const page = await import(`${S}/pages/replay.js`);
page.timing.pollMs = 5;
page.timing.settleMs = 40;
page.timing.limitMs = 2000;
const cleanup = await page.render(main, ctx);
assert.equal(document.title, "Replay");
assert.match(main.textContent, /America\/New_York/);
const from = main.querySelector("#replay-from");
const to = main.querySelector("#replay-to");
assert.match(from.value, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/);
assert.match(to.value, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/);
assert.equal(from.attributes.type, "datetime-local");
const boxes = main.querySelector("#replay-cameras").querySelectorAll("input");
assert.deepEqual(
  boxes.map((b) => b.attributes.value),
  ["gate", "driveway", "circle", "porch", "garage"],
);
assert.ok(boxes.every((b) => b.checked));
assert.match(main.querySelector("#replay-cameras").textContent, /Driveway/);

// Preview: a dry run for the chosen cameras, listing what it would feed
from.value = "2026-12-16T14:00";
to.value = "2026-12-16T14:30";
boxes[2].checked = false;
main.querySelector("#replay-preview").dispatch("click");
await until(() => main.querySelector("#replay-summary"), "the preview");
assert.deepEqual(posts.at(-1), {
  from: "2026-12-16T14:00", to: "2026-12-16T14:30",
  cameras: ["gate", "driveway", "porch", "garage"], dry_run: true,
});
assert.equal(
  main.querySelector("#replay-summary").textContent,
  "Replay would feed 2 detections (1 detection in this window is already known). " +
    "Nothing was fed.",
);
const items = main.querySelector("#replay-detections").querySelectorAll("li");
assert.equal(items.length, 2);
assert.match(items[1].textContent, /2:05:06 PM/);
assert.match(items[1].textContent, /Driveway/);
assert.match(items[1].textContent, /Vehicle, License plate/);
assert.equal(main.querySelector("#replay-visits"), null);
assert.equal(pages.length, 0, "a preview does not wait for visits");

// Replay: every camera ticked sends null; then the replayed visit in the window appears
boxes[2].checked = true;
main.querySelector("#replay-run").dispatch("click");
await until(() => main.querySelector("#replay-visits"), "the wait");
assert.equal(posts.at(-1).cameras, null);
assert.equal(posts.at(-1).dry_run, false);
assert.match(main.querySelector("#replay-summary").textContent, /^Fed 2 detections/);
const visitItems = () => main.querySelector("#replay-visits").querySelectorAll("li");
await until(() => visitItems().length > 0, "the visit link");
const links = main.querySelector("#replay-visits").querySelectorAll("a");
assert.deepEqual(links.map((a) => a.attributes.href), ["/visits/01JREPLAYED"]);
assert.match(main.querySelector("#replay-visits").textContent, /Ready/);
assert.ok(pages.includes("01JNEWER"), "pages past newer visits");
const waitText = () => main.querySelector("#replay-wait").textContent;
await until(() => /ready/.test(waitText()), "the end of the wait");
assert.equal(main.querySelector("#replay-wait").textContent, "The replayed visit is ready.");
const pollsDone = pages.length;
await tick(60);
assert.equal(pages.length, pollsDone, "polling stopped");

// Errors are shown in words
const busy =
  "A visit is open right now, and past detections cannot join a live visit. " +
  "Try again in a minute.";
const unreachable =
  "Worker unreachable: the web app could not reach the worker (ConnectError). " +
  "Check that the worker container is running, then try again.";
const tooLong = "The window is longer than 6 hours; replay a shorter one";
const protect = "Could not list Protect's events: boom";
const failures = [
  [409, busy, /Try again in a minute/],
  [400, tooLong, /longer than 6 hours/],
  [400, "To must be after From", /To must be after From/],
  [502, unreachable, /^Worker unreachable/],
  [502, protect, /^The replay failed: Could not list Protect's events: boom/],
];
for (const [status, detail, expected] of failures) {
  replayFailure = { status, body: { detail } };
  main.querySelector("#replay-run").dispatch("click");
  await until(() => main.querySelector("#replay-result").querySelector(".notice"), "an error");
  assert.match(main.querySelector("#replay-result").querySelector(".notice").textContent, expected);
  assert.equal(main.querySelector("#replay-run").disabled, false);
}
replayFailure = null;

// Nothing new fed: said plainly, and no waiting for a visit
nothingNew = true;
const pagesBefore = pages.length;
main.querySelector("#replay-run").dispatch("click");
await until(() => main.querySelector("#replay-summary"), "the empty answer");
assert.equal(
  main.querySelector("#replay-summary").textContent,
  "Nothing new was fed (3 detections in this window are already known), " +
    "so no new visit will be made.",
);
await tick(30);
assert.equal(main.querySelector("#replay-visits"), null);
assert.equal(pages.length, pagesBefore);

// No camera ticked: refused in the page, nothing sent
const before = posts.length;
for (const b of boxes) b.checked = false;
main.querySelector("#replay-preview").dispatch("click");
await tick();
assert.equal(posts.length, before);
assert.match(main.querySelector("#replay-result").textContent, /Pick at least one camera/);
cleanup();

// the router renders the page for /replay and marks its tab
window.location.href = "http://127.0.0.1:8000/replay";
await import(`${S}/app.js`);
const mainText = () => document.getElementById("main").textContent;
await until(() => /Replay a past visit/.test(mainText()), "the routed page");
assert.equal(document.title, "Replay · Protect Visits");
console.log("replay smoke ok");
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_replay_page_under_a_fake_dom(tmp_path: Path) -> None:
    """C12b: the Replay page's Preview, Replay with its wait for the visit, and errors."""
    assert NODE is not None
    (tmp_path / "fakedom.mjs").write_text(FAKE_DOM, encoding="utf-8")
    (tmp_path / "replay.mjs").write_text(REPLAY_SMOKE, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "replay.mjs")],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        env={**os.environ, "PV_STATIC_DIR": str(STATIC_DIR), "TZ": "UTC"},
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "replay smoke ok" in result.stdout
