"""C10 checks that need no browser: serving, CSP-safe markup, manifest, icons, JS.

- Every file under ``web/static`` is served by the C9 app with the right type.
- ``index.html`` uses only same-origin assets, with no inline script or style and
  no ``style`` attributes (the CSP forbids them).
- The manifest has the required fields and its icons exist with the declared sizes.
- Static files name no third-party origins.
- With Node available: ``node --check`` on every script, and behavior checks of
  the pure modules (format, timeline) and of the service worker (in a ``vm``
  sandbox with fake ``registration`` and ``clients``).
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from protect_visits.web.app import STATIC_DIR
from protect_visits.web.files import CONTENT_SECURITY_POLICY
from test_c9_support import build_client, open_config

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

EXPECTED_TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".css": "text/css",
    ".webmanifest": "application/manifest+json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}
TEXT_SUFFIXES = {".html", ".js", ".css", ".webmanifest", ".svg", ".json", ".txt"}
# XML namespace names are identifiers, not fetched resources.
ALLOWED_URLS = {"http://www.w3.org/2000/svg"}
SPA_PATHS = ("/", "/visits/01JFAKEVISITID0000000000", "/plates", "/stats", "/replay", "/settings")


def static_files() -> list[Path]:
    return sorted(p for p in STATIC_DIR.rglob("*") if p.is_file())


def rel(path: Path) -> str:
    return path.relative_to(STATIC_DIR).as_posix()


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    _, c = build_client(open_config(tmp_path))
    with c:
        yield c


# -- serving ---------------------------------------------------------------------------


def test_static_tree_has_the_expected_files() -> None:
    names = {rel(p) for p in static_files()}
    for required in (
        "index.html",
        "sw.js",
        "manifest.webmanifest",
        "css/app.css",
        "js/app.js",
        "js/pages/visits.js",
        "js/pages/visit.js",
        "js/pages/plates.js",
        "js/pages/settings.js",
        "js/pages/replay.js",
        "icons/icon-192.png",
        "icons/icon-512.png",
        "icons/icon-maskable-512.png",
    ):
        assert required in names, required
    assert all(p.suffix in EXPECTED_TYPES for p in static_files()), names


def test_every_static_file_is_served_with_its_type(client: TestClient) -> None:
    for path in static_files():
        url = "/" + rel(path)
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.content == path.read_bytes(), url
        media_type = response.headers["content-type"].split(";")[0].strip()
        assert media_type == EXPECTED_TYPES[path.suffix], (url, media_type)
        assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_spa_routes_serve_index_and_worker_scope(client: TestClient) -> None:
    index = (STATIC_DIR / "index.html").read_bytes()
    for url in SPA_PATHS:
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.content == index, url
    sw = client.get("/sw.js")
    assert sw.headers["service-worker-allowed"] == "/"
    assert sw.headers["content-type"].startswith("text/javascript")


# -- index.html ------------------------------------------------------------------------


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.inline_script = False
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._in_script = tag == "script"

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline_script = True


def parse_index() -> _Collector:
    parser = _Collector()
    parser.feed((STATIC_DIR / "index.html").read_text(encoding="utf-8"))
    parser.close()
    return parser


def assert_local(url: str | None) -> None:
    assert url, "missing URL"
    assert url.startswith("/") and not url.startswith("//"), url
    target = STATIC_DIR / url.lstrip("/").split("?")[0]
    assert target.is_file() or url == "/", url


def test_index_has_no_inline_script_or_style() -> None:
    parsed = parse_index()
    assert not parsed.inline_script
    for tag, attrs in parsed.tags:
        assert tag != "style", "inline <style> is blocked by the CSP"
        assert "style" not in attrs, f"style attribute on <{tag}>"
        assert not any(name.startswith("on") for name in attrs), f"event handler on <{tag}>"


def test_index_references_only_same_origin_assets() -> None:
    parsed = parse_index()
    scripts = [a for t, a in parsed.tags if t == "script"]
    assert scripts, "no script"
    for attrs in scripts:
        assert attrs.get("type") == "module"
        assert_local(attrs.get("src"))
    for tag, attrs in parsed.tags:
        if tag == "link":
            assert_local(attrs.get("href"))
        if tag == "img":
            assert_local(attrs.get("src"))
        if tag == "a":
            href = attrs.get("href") or ""
            assert href.startswith(("/", "#")), href
    manifest = [a for t, a in parsed.tags if t == "link" and a.get("rel") == "manifest"]
    assert len(manifest) == 1
    assert manifest[0]["href"] == "/manifest.webmanifest"
    assert manifest[0].get("crossorigin") == "use-credentials"
    viewport = [a for t, a in parsed.tags if t == "meta" and a.get("name") == "viewport"]
    assert viewport and "width=device-width" in (viewport[0].get("content") or "")


def test_scripts_never_write_inline_styles_or_html() -> None:
    forbidden = re.compile(
        r"\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML|document\.write|"
        r"setAttribute\(\s*[\"']style|\beval\(|new Function\("
    )
    for path in static_files():
        if path.suffix == ".js":
            match = forbidden.search(path.read_text(encoding="utf-8"))
            assert match is None, (rel(path), match and match.group(0))


def test_no_third_party_urls() -> None:
    url_re = re.compile(r"https?://[^\s\"'<>)`]+")
    for path in static_files():
        if path.suffix not in TEXT_SUFFIXES:
            continue
        found = set(url_re.findall(path.read_text(encoding="utf-8"))) - ALLOWED_URLS
        assert not found, (rel(path), found)


# -- manifest and icons ----------------------------------------------------------------


def png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", path
    assert data[12:16] == b"IHDR", path
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def test_manifest() -> None:
    manifest = json.loads((STATIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["name"] == "Protect Visits"
    assert manifest["short_name"]
    assert manifest["start_url"] == "/"
    assert manifest["scope"] == "/"
    assert manifest["display"] == "standalone"
    assert re.fullmatch(r"#[0-9a-fA-F]{6}", manifest["theme_color"])
    assert re.fullmatch(r"#[0-9a-fA-F]{6}", manifest["background_color"])
    icons = manifest["icons"]
    purposes: dict[str, set[str]] = {}
    for icon in icons:
        assert icon["type"] == "image/png"
        path = STATIC_DIR / icon["src"].lstrip("/")
        assert path.is_file(), icon["src"]
        width, height = (int(n) for n in icon["sizes"].split("x"))
        assert png_size(path) == (width, height), icon["src"]
        for purpose in icon.get("purpose", "any").split():
            purposes.setdefault(purpose, set()).add(icon["sizes"])
    assert {"192x192", "512x512"} <= purposes["any"]
    assert purposes.get("maskable"), "no maskable icon"


def test_apple_touch_icon_size() -> None:
    assert png_size(STATIC_DIR / "icons" / "apple-touch-icon.png") == (180, 180)


# -- service worker shell list ---------------------------------------------------------


def shell_list() -> list[str]:
    text = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    match = re.search(r"const SHELL = \[(.*?)\];", text, re.S)
    assert match, "SHELL list not found in sw.js"
    return re.findall(r"\"([^\"]+)\"", match.group(1))


def test_service_worker_shell_covers_the_app() -> None:
    shell = shell_list()
    for entry in shell:
        assert entry == "/" or (STATIC_DIR / entry.lstrip("/")).is_file(), entry
        assert not entry.startswith(("/api/", "/media/")), entry
    for path in static_files():
        if path.suffix in (".js", ".css") and path.name != "sw.js":
            assert "/" + rel(path) in shell, f"{rel(path)} is not in the app shell"


# -- JavaScript (Node) -----------------------------------------------------------------


@needs_node
def test_node_check_every_script() -> None:
    assert NODE is not None
    for path in static_files():
        if path.suffix == ".js":
            result = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True)
            assert result.returncode == 0, (rel(path), result.stderr)


def run_node(script: str) -> str:
    assert NODE is not None
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        cwd=STATIC_DIR,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout


FORMAT_CHECKS = r"""
import assert from "node:assert/strict";
import * as f from "./js/format.js";
const tz = { locale: "en-US", timeZone: "America/New_York", now: new Date("2026-12-17T20:00:00Z") };
assert.equal(f.formatDuration(218, false), "4 min");
assert.equal(f.toMs("2026-12-17T03:23:27.123456Z"), Date.UTC(2026, 11, 17, 3, 23, 27, 123));
assert.equal(f.toMs("2026-12-17T03:23:27Z"), Date.UTC(2026, 11, 17, 3, 23, 27));
assert.equal(f.toMs("not a time"), null);
assert.equal(f.toMs(null), null);
assert.equal(f.formatDuration(150, false), "3 min");
assert.equal(f.formatDuration(45, false), "45 s");
assert.equal(f.formatDuration(900, true), "15+ min");
assert.equal(f.formatDuration(null, true), "15+ min");
assert.equal(f.formatDuration(null, false), "—");
assert.equal(f.formatShare(2 / 3), "67%");
assert.equal(f.formatShare(null), "—");
assert.equal(f.formatConfidence(87), "87%");
assert.equal(f.formatClock("2026-12-17T19:14:03Z", tz), "2:14 PM");
assert.equal(f.formatClock("2026-12-17T19:14:03Z", { ...tz, seconds: true }), "2:14:03 PM");
assert.equal(f.formatDay("2026-12-17T19:14:03Z", tz), "Today");
assert.equal(f.formatDay("2026-12-17T03:00:00Z", tz), "Yesterday");  // 10 PM the day before, local
assert.equal(f.formatDay("2026-12-14T15:00:00Z", tz), "Mon, Dec 14");
assert.equal(f.formatDay("2025-12-14T15:00:00Z", tz), "Sun, Dec 14, 2025");
assert.equal(f.formatWhen("2026-12-17T19:14:03Z", tz), "Today, 2:14 PM");
// datetime-local values for the replay form, as wall-clock time in a given zone
const ny = "America/New_York";
assert.equal(f.toLocalInput(Date.UTC(2026, 11, 16, 19, 5, 59), ny), "2026-12-16T14:05");
assert.equal(f.toLocalInput(Date.UTC(2026, 6, 4, 4, 0), ny), "2026-07-04T00:00");
assert.equal(f.toLocalInput(Date.UTC(2026, 11, 16, 23, 30), "Europe/Prague"), "2026-12-17T00:30");
assert.equal(f.directionLabel("incoming"), "Incoming");
assert.equal(f.directionLabel("unknown"), "Direction unknown");
const key =
  "BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U";
const bytes = f.base64UrlToBytes(key);
assert.equal(bytes.length, 65);
assert.equal(bytes[0], 4);
assert.equal(f.bytesToBase64Url(bytes), key);
assert.equal(f.bytesToBase64Url(bytes.buffer), key);
assert.ok(f.isVisitId("01JFAKEVISITID0000000000"));
assert.ok(!f.isVisitId("../etc"));
console.log("format ok");
"""

TIMELINE_CHECKS = r"""
import assert from "node:assert/strict";
import { layoutTimeline, videoOffset, wallTime, timeRange } from "./js/timeline.js";
const detail = {
  start: "2026-12-17T14:00:05Z", end: "2026-12-17T14:00:25Z", closed_at: null,
  window: { start: "2026-12-17T14:00:00Z", end: "2026-12-17T14:00:30Z" },
  cameras: [
    { key: "gate", name: "Gate" },
    { key: "driveway", name: "Driveway" },
    { key: "porch", name: "Porch" },
  ],
  detections: [
    { event_id: "e1", camera_key: "gate", camera_name: "Gate", types: ["vehicle"],
      start: "2026-12-17T14:00:05Z", end: "2026-12-17T14:00:11Z" },
    { event_id: "e2", camera_key: "driveway", camera_name: "Driveway", types: ["person"],
      start: "2026-12-17T14:00:15Z", end: null },
  ],
  plate_reads: [
    { plate: "ABC123", camera_key: "gate", camera_name: "Gate", event_id: "e1",
      at: "2026-12-17T14:00:08Z", direction_hint: "outgoing" },
    { plate: "XYZ789", camera_key: "driveway", camera_name: "Driveway", event_id: "e2",
      at: null, direction_hint: "incoming" },
  ],
  sequence_plan: [
    { camera_key: "gate", start: "2026-12-17T14:00:00Z", end: "2026-12-17T14:00:12Z" },
    { camera_key: "driveway", start: "2026-12-17T14:00:14Z", end: "2026-12-17T14:00:30Z" },
  ],
};
const layout = layoutTimeline(detail);
assert.deepEqual(layout.rows.map((r) => r.key), ["gate", "driveway", "porch"]);
const [gate, driveway, porch] = layout.rows;
assert.equal(gate.bars.length, 1);
assert.ok(Math.abs(gate.bars[0].left - 100 * 5 / 30) < 1e-9);
assert.ok(Math.abs(gate.bars[0].width - 100 * 6 / 30) < 1e-9);
assert.equal(gate.bars[0].person, false);
assert.ok(Math.abs(gate.markers[0].left - 100 * 8 / 30) < 1e-9);
assert.equal(driveway.bars[0].open, true);
assert.equal(driveway.bars[0].person, true);
assert.ok(Math.abs(driveway.bars[0].left + driveway.bars[0].width - 100) < 1e-9);
assert.equal(driveway.markers[0].exact, false);  // no time: placed at its detection
assert.ok(Math.abs(driveway.markers[0].left - 50) < 1e-9);
assert.equal(porch.bars.length, 0);
const t = (s) => Date.parse(s);
assert.equal(videoOffset("grid", t("2026-12-17T14:00:08Z"), detail), 8);
assert.equal(wallTime("grid", 8, detail), t("2026-12-17T14:00:08Z"));
assert.equal(videoOffset("sequence", t("2026-12-17T14:00:08Z"), detail), 8);
assert.equal(videoOffset("sequence", t("2026-12-17T14:00:13Z"), detail), 12);  // in the gap
assert.equal(videoOffset("sequence", t("2026-12-17T14:00:20Z"), detail), 18);
assert.equal(wallTime("sequence", 18, detail), t("2026-12-17T14:00:20Z"));
assert.equal(wallTime("sequence", 99, detail), t("2026-12-17T14:00:30Z"));
const noWindow = { ...detail, window: null, sequence_plan: [] };
const range = timeRange(noWindow);
assert.equal(range.start, t("2026-12-17T14:00:05Z"));
assert.equal(range.end, t("2026-12-17T14:00:25Z"));
assert.equal(videoOffset("grid", t("2026-12-17T14:00:08Z"), noWindow), null);
assert.equal(videoOffset("sequence", t("2026-12-17T14:00:08Z"), noWindow), null);
assert.equal(layoutTimeline({ cameras: [], detections: [], plate_reads: [] }), null);
console.log("timeline ok");
"""

SW_CHECKS = r"""
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const origin = "http://127.0.0.1:8000";
const listeners = {};
const shown = [];
const opened = [];
const focused = [];
let windows = [];
const cacheStore = new Map();
const self = {
  location: new URL(origin + "/sw.js"),
  addEventListener: (type, fn) => { listeners[type] = fn; },
  skipWaiting: () => {},
  registration: { showNotification: async (title, options) => { shown.push({ title, options }); } },
  clients: {
    claim: async () => {},
    matchAll: async () => windows,
    openWindow: async (url) => { opened.push(url); return { url }; },
  },
};
const caches = {
  open: async () => ({
    put: async (k, v) => cacheStore.set(k, v),
    match: async (k) => cacheStore.get(k),
  }),
  keys: async () => [], delete: async () => true,
};
const offline = async () => { throw new Error("offline"); };
const context = vm.createContext({ self, caches, URL, Set, Promise, fetch: offline });
vm.runInContext(readFileSync("sw.js", "utf8"), context, { filename: "sw.js" });

function event(extra) {
  const waits = [];
  return { waits, waitUntil: (p) => waits.push(p), ...extra };
}
async function settle(ev) { await Promise.all(ev.waits); }

// push with a full visit payload
const payload = { title: "Visit at 2:14 PM", body: "Gate, Driveway · 4 min · Plate ABC123",
  url: "/visits/01JFAKE", image: "/media/01JFAKE/poster.jpg", tag: "01JFAKE" };
let ev = event({ data: { json: () => payload, text: () => JSON.stringify(payload) } });
listeners.push(ev);
await settle(ev);
assert.equal(shown.length, 1);
assert.equal(shown[0].title, "Visit at 2:14 PM");
assert.equal(shown[0].options.body, payload.body);
assert.equal(shown[0].options.tag, "01JFAKE");
assert.equal(shown[0].options.image, "/media/01JFAKE/poster.jpg");
assert.deepEqual({ ...shown[0].options.data }, { url: "/visits/01JFAKE" });

// the test payload has no image; a foreign URL is not followed
const foreign = { title: "Protect Visits", body: "Test", url: "https://evil.example/x", tag: "t" };
ev = event({ data: { json: () => foreign } });
listeners.push(ev);
await settle(ev);
assert.equal("image" in shown[1].options, false);
assert.equal(shown[1].options.data.url, "/");

// an empty push still shows something
ev = event({ data: null });
listeners.push(ev);
await settle(ev);
assert.equal(shown[2].title, "Protect Visits");

// synthetic events cannot be extended: the handler must not throw
const refuse = () => { throw new Error("InvalidStateError"); };
listeners.push({ data: { json: () => payload }, waitUntil: refuse });

// click with no matching window opens one
let closed = 0;
ev = event({ notification: { data: { url: "/visits/01JFAKE" }, close: () => { closed += 1; } } });
windows = [{ url: origin + "/", focus: async () => focused.push("/") }];
listeners.notificationclick(ev);
await settle(ev);
assert.equal(closed, 1);
assert.deepEqual(opened, [origin + "/visits/01JFAKE"]);

// click with a window already on that URL focuses it
windows = [{ url: origin + "/visits/01JFAKE", focus: async () => focused.push("visit") }];
ev = event({ notification: { data: { url: "/visits/01JFAKE" }, close: () => {} } });
listeners.notificationclick(ev);
await settle(ev);
assert.deepEqual(focused, ["visit"]);
assert.equal(opened.length, 1);

// fetch: API and media are left alone, shell files and pages are answered
const responded = [];
function fetchEvent(url, mode = "cors", method = "GET") {
  const respondWith = (p) => { responded.push(url); p.catch(() => {}); };
  return { request: { url: origin + url, mode, method }, respondWith };
}
listeners.fetch(fetchEvent("/api/visits"));
listeners.fetch(fetchEvent("/media/01JFAKE/grid.mp4"));
listeners.fetch(fetchEvent("/api/visits/1", "cors", "DELETE"));
listeners.fetch(fetchEvent("/healthz"));
listeners.fetch(fetchEvent("/js/app.js"));
listeners.fetch(fetchEvent("/visits/01JFAKE", "navigate"));
listeners.fetch(fetchEvent("/settings", "navigate"));
listeners.fetch(fetchEvent("/replay", "navigate"));
listeners.fetch(fetchEvent("/api/replay", "cors", "POST"));
assert.deepEqual(responded, ["/js/app.js", "/visits/01JFAKE", "/settings", "/replay"]);
console.log("sw ok");
"""


@needs_node
def test_format_module() -> None:
    assert "format ok" in run_node(FORMAT_CHECKS)


@needs_node
def test_timeline_module() -> None:
    assert "timeline ok" in run_node(TIMELINE_CHECKS)


@needs_node
def test_service_worker_handlers() -> None:
    assert "sw ok" in run_node(SW_CHECKS)
