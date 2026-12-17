"""C10 acceptance in Chromium (Playwright), against the real C9 app.

The web app runs under uvicorn on a free local port with Access checks off,
over a seeded catalog and data dir (real MP4s from
``write_synthetic_clip_sync`` and a JPEG poster made by ffmpeg). Each test gets a
fresh persistent Chromium profile (a persistent profile is not "incognito",
which Chrome's installability check would reject) with a 360x740 mobile
viewport, New York time and notifications allowed.

- Acceptance 1: the list renders and pages; filters; the Grid/Sequence toggle
  switches the video source and is remembered; delete removes the card (and a
  busy visit gives the friendly 409 message); the plates page shows the fixture
  numbers.
- Acceptance 2: a synthetic push event in the service worker shows a notification
  with the payload's title and tag; a synthetic click opens ``/visits/<id>``.
- Acceptance 3: Lighthouse's PWA category no longer exists, so installability is
  checked with CDP ``Page.getInstallabilityErrors`` (no errors).
- Acceptance 4: no horizontal scrolling on any page at 360 px.
- C12b acceptance 2: on the Replay page, Preview then Replay against a stub
  worker (an ``httpx.MockTransport`` given to ``create_app``) show the
  detections, then a link to the replayed visit once the visits API returns it
  (the stub stores that visit in the catalog a moment after the real run).

Skipped, with the reason, when Playwright's Chromium is not installed
(``python -m playwright install --with-deps chromium``).
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import uvicorn
from playwright.sync_api import (
    BrowserContext,
    Page,
    Playwright,
    ViewportSize,
    Worker,
    expect,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError

from c0_samples import REQUIRED_ENV, make_visit
from protect_visits.config import Config
from protect_visits.models import Visit, VisitState
from protect_visits.replay import format_local
from protect_visits.testing import write_synthetic_clip_sync
from protect_visits.timeutil import to_iso_z
from protect_visits.web.app import create_app
from test_c9_support import VAPID_KEYS, RecordingSender, open_config, seed_visit

CHANNEL = "chromium"  # full Chromium in the new headless mode
VIEWPORT: ViewportSize = {"width": 360, "height": 740}
TIMEOUT_MS = 15_000
FILLERS = 31  # plus the newest and the failed visit: 33 listed, two pages of 30


# -- browser and media -----------------------------------------------------------------


@pytest.fixture(scope="module")
def pw() -> Iterator[Playwright]:
    try:
        manager = sync_playwright().start()
    except Exception as exc:  # the Playwright driver itself is unusable
        pytest.skip(f"Playwright cannot start: {exc}")
    try:
        try:
            browser = manager.chromium.launch(channel=CHANNEL, headless=True)
        except PlaywrightError as exc:
            first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else "unknown error"
            pytest.skip(
                "Chromium for Playwright is not installed "
                f"(python -m playwright install --with-deps chromium): {first_line}"
            )
        browser.close()
        yield manager
    finally:
        manager.stop()


@dataclass(frozen=True)
class Media:
    grid: bytes
    sequence: bytes
    poster: bytes


@pytest.fixture(scope="module")
def media(pw: Playwright, tmp_path_factory: pytest.TempPathFactory) -> Media:
    d = tmp_path_factory.mktemp("c10-media")
    start = datetime(2026, 12, 17, 14, 0, 0, tzinfo=UTC)
    write_synthetic_clip_sync(
        d / "grid.mp4", start, start + timedelta(seconds=6), label="GRID", cam_code=0
    )
    write_synthetic_clip_sync(
        d / "sequence.mp4", start, start + timedelta(seconds=6), label="SEQUENCE", cam_code=4
    )
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi",
            "-i", "color=c=0x336677:s=640x360", "-frames:v", "1", str(d / "poster.jpg"),
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return Media(
        grid=(d / "grid.mp4").read_bytes(),
        sequence=(d / "sequence.mp4").read_bytes(),
        poster=(d / "poster.jpg").read_bytes(),
    )


# -- seeded site -----------------------------------------------------------------------


# C12b: the window the replay test types (New York wall-clock, two days back so no seeded
# visit is near it) and the replayed visit the stub worker makes in it.
_NEW_YORK = ZoneInfo("America/New_York")
_REPLAY_DAY = (datetime.now(UTC) - timedelta(days=2)).astimezone(_NEW_YORK).date()
_REPLAY_START = datetime.combine(_REPLAY_DAY, dt_time(14, 0), tzinfo=_NEW_YORK)
REPLAY_FROM = _REPLAY_START.strftime("%Y-%m-%dT%H:%M")  # 2:00 PM
REPLAY_TO = (_REPLAY_START + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M")
REPLAY_VISIT_START = (_REPLAY_START + timedelta(minutes=5)).astimezone(UTC)  # 2:05 PM


@dataclass
class ReplayStub:
    """Stands in for the worker's ``POST /admin/replay/<secret>``.

    A real (not dry) run stores a replayed visit with a start in the window, one
    second later, as the worker would once the visit is rendered.
    """

    config: Config
    poster: bytes
    requests: list[httpx.Request] = field(default_factory=list)
    replayed: Visit | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        detections = [
            {
                "camera_key": key,
                "start": to_iso_z(REPLAY_VISIT_START + timedelta(seconds=offset)),
                "local_start": format_local(
                    REPLAY_VISIT_START + timedelta(seconds=offset), _NEW_YORK
                ),
                "types": types,
                "event_id": f"r-{offset}",
            }
            for key, offset, types in (
                ("gate", 0, ["vehicle", "licensePlate"]),
                ("driveway", 6, ["vehicle"]),
            )
        ]
        if not body["dry_run"] and self.replayed is None:
            visit = make_visit(REPLAY_VISIT_START, event_prefix="r").model_copy(
                update={"replayed": True}
            )
            self.replayed = visit
            threading.Timer(
                1.0,
                seed_visit,
                args=(self.config, visit),
                kwargs={"files": {"poster.jpg": self.poster}},
            ).start()
        answer = {
            "dry_run": body["dry_run"],
            "fed": 0 if body["dry_run"] else len(detections),
            "skipped": 1,
            "timezone": "America/New_York",
            "detections": detections,
        }
        return httpx.Response(200, json=answer)


@dataclass
class Site:
    base: str
    config: Config
    newest: Visit  # ready, plates, grid + sequence + poster
    failed: Visit  # failed, no plates, no media
    busy: Visit  # rendering, not listed
    capped: Visit  # a capped filler
    fillers: list[Visit] = field(default_factory=list)
    replayed: Visit | None = None  # a filler fed by ``protect-visits replay`` (C12)
    worker: ReplayStub | None = None  # the stub worker behind ``POST /api/replay`` (C12b)

    def url(self, path: str) -> str:
        return self.base + path


def seed(config: Config, media: Media) -> Site:
    now = datetime.now(UTC).replace(microsecond=0)
    fillers: list[Visit] = []
    capped: Visit | None = None
    replayed: Visit | None = None
    for i in range(FILLERS):
        start = now - timedelta(hours=3, minutes=5 * i)
        visit = make_visit(start, event_prefix=f"f{i}", with_plates=i % 3 == 0)
        if i == 1:
            visit = visit.model_copy(update={"capped": True, "end": start + timedelta(minutes=15)})
            capped = visit
        if i == 2:
            visit = visit.model_copy(update={"replayed": True})
            replayed = visit
        seed_visit(config, visit, files={"poster.jpg": media.poster})
        fillers.append(visit)
    assert capped is not None
    newest = make_visit(now - timedelta(hours=1), event_prefix="m")
    seed_visit(
        config,
        newest,
        files={"grid.mp4": media.grid, "sequence.mp4": media.sequence, "poster.jpg": media.poster},
    )
    failed = make_visit(
        now - timedelta(hours=2), event_prefix="x", with_plates=False, state=VisitState.FAILED
    ).model_copy(update={"error": "export failed: camera offline"})
    seed_visit(config, failed, files={})
    busy = make_visit(now - timedelta(minutes=30), event_prefix="b", state=VisitState.RENDERING)
    seed_visit(config, busy, with_dir=False)
    return Site("", config, newest, failed, busy, capped, fillers, replayed)


@pytest.fixture
def site(pw: Playwright, media: Media, tmp_path: Path) -> Iterator[Site]:
    config = open_config(tmp_path)
    seeded = seed(config, media)
    seeded.worker = ReplayStub(config, media.poster)
    app = create_app(
        config,
        push_sender=RecordingSender(),
        vapid_keys=VAPID_KEYS,
        worker_transport=httpx.MockTransport(seeded.worker.handler),
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off")
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("the web app did not start")
        time.sleep(0.05)
    seeded.base = f"http://127.0.0.1:{port}"
    try:
        yield seeded
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()


@dataclass
class Browser:
    context: BrowserContext
    page: Page
    problems: list[str]


@pytest.fixture
def browser(pw: Playwright, site: Site, tmp_path: Path) -> Iterator[Browser]:
    context = pw.chromium.launch_persistent_context(
        str(tmp_path / "profile"),
        channel=CHANNEL,
        headless=True,
        viewport=VIEWPORT,
        device_scale_factor=2,
        is_mobile=True,
        has_touch=True,
        locale="en-US",
        timezone_id="America/New_York",
    )
    context.set_default_timeout(TIMEOUT_MS)
    context.grant_permissions(["notifications"], origin=site.base)
    page = context.pages[0] if context.pages else context.new_page()
    problems: list[str] = []
    page.on("pageerror", lambda exc: problems.append(f"page error: {exc}"))

    def on_console(message: Any) -> None:
        text = str(message.text)
        if "Content Security Policy" in text or "Refused to" in text:
            problems.append(f"CSP: {text}")

    page.on("console", on_console)
    try:
        yield Browser(context, page, problems)
    finally:
        context.close()
    assert not problems, problems


def wait_for_worker(b: Browser) -> Worker:
    """Wait until the service worker is active and controls the page."""
    b.page.evaluate("async () => { await navigator.serviceWorker.ready; }")
    deadline = time.monotonic() + 10
    while not b.context.service_workers:
        if time.monotonic() > deadline:
            raise AssertionError("no service worker in the context")
        time.sleep(0.1)
    return b.context.service_workers[0]


# -- acceptance 1 ----------------------------------------------------------------------


def test_list_renders_pages_and_filters(site: Site, browser: Browser) -> None:
    page = browser.page
    page.goto(site.url("/"))
    cards = page.locator("#visit-list .card")
    expect(cards).to_have_count(30)
    first = page.locator(f'li[data-visit-id="{site.newest.id}"]')
    expect(first).to_contain_text("4 min")
    expect(first.locator(".chip")).to_have_text(["Gate", "Driveway", "Porch"])
    expect(first.locator(".plate")).to_have_text(["ABC123", "XYZ789"])
    expect(first.locator("img.poster")).to_have_attribute(
        "src", f"/media/{site.newest.id}/poster.jpg"
    )
    failed = page.locator(f'li[data-visit-id="{site.failed.id}"]')
    expect(failed.locator(".badge")).to_have_text("Failed")
    expect(failed).to_contain_text("export failed: camera offline")
    expect(page.locator(f'li[data-visit-id="{site.capped.id}"]')).to_contain_text("15+ min")
    expect(page.locator(f'li[data-visit-id="{site.busy.id}"]')).to_have_count(0)
    # C12: a replayed visit has a "Replay" badge; a live one has none.
    assert site.replayed is not None
    replayed = page.locator(f'li[data-visit-id="{site.replayed.id}"]')
    expect(replayed.locator(".badge-replay")).to_have_text("Replay")
    expect(page.locator(".badge-replay")).to_have_count(1)

    # Infinite scroll loads the second page.
    page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
    expect(cards).to_have_count(FILLERS + 2)
    expect(page.locator(".list-end")).to_have_text("That's all the visits.")
    ids = page.locator("#visit-list > li").evaluate_all("els => els.map(e => e.dataset.visitId)")
    expected = [v.id for v in sorted([site.newest, site.failed, *site.fillers], key=lambda v: v.id)]
    assert ids == expected[::-1]

    # Filters: with a plate, then a camera nobody saw.
    page.select_option("select[name=has_plate]", "true")
    expect(page).to_have_url(site.url("/?has_plate=true"))
    expect(cards).to_have_count(12)
    page.select_option("select[name=has_plate]", "")
    page.select_option("select[name=camera]", "circle")
    expect(page.locator(".list-end")).to_have_text("No visits match these filters.")
    expect(cards).to_have_count(0)

    # A card opens its visit.
    page.goto(site.url("/"))
    page.locator(f'li[data-visit-id="{site.newest.id}"] a').click()
    expect(page).to_have_url(site.url(f"/visits/{site.newest.id}"))
    expect(page.locator("video#player")).to_be_attached()
    expect(page.locator(".badge-replay")).to_have_count(0)

    # The replayed visit's page shows the badge too.
    page.goto(site.url(f"/visits/{site.replayed.id}"))
    expect(page.locator(".visit-head .badge-replay")).to_have_text("Replay")


def test_toggle_switches_source_and_is_remembered(site: Site, browser: Browser) -> None:
    page = browser.page
    vid = site.newest.id
    page.goto(site.url(f"/visits/{vid}"))
    video = page.locator("video#player")
    grid = page.locator('.toggle button[data-mode="grid"]')
    sequence = page.locator('.toggle button[data-mode="sequence"]')
    expect(video).to_have_attribute("src", f"/media/{vid}/grid.mp4")
    expect(grid).to_have_attribute("aria-pressed", "true")
    for name in ("controls", "playsinline"):
        assert video.get_attribute(name) is not None, name
    assert video.get_attribute("preload") == "metadata"

    sequence.click()
    expect(video).to_have_attribute("src", f"/media/{vid}/sequence.mp4")
    expect(sequence).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("() => localStorage.getItem('pv.videoMode')") == "sequence"

    page.reload()
    expect(video).to_have_attribute("src", f"/media/{vid}/sequence.mp4")
    expect(sequence).to_have_attribute("aria-pressed", "true")

    grid.click()
    expect(video).to_have_attribute("src", f"/media/{vid}/grid.mp4")
    assert page.evaluate("() => localStorage.getItem('pv.videoMode')") == "grid"

    # Timeline: a row per camera, a bar per detection, a marker per plate read.
    expect(page.locator("#timeline .tl-row")).to_have_count(3)
    expect(page.locator("#timeline .tl-bar")).to_have_count(4)
    expect(page.locator("#timeline .tl-marker")).to_have_count(2)
    plates = page.locator("#plates .plate-read")
    expect(plates).to_have_count(2)
    expect(page.locator("#plates")).to_contain_text("UPS truck")
    expect(page.locator("#plates")).to_contain_text("Outgoing")

    # The failed visit has no video and says why.
    page.goto(site.url(f"/visits/{site.failed.id}"))
    expect(page.locator("main")).to_contain_text("export failed: camera offline")
    expect(page.locator("main")).to_contain_text("There is no video for this visit.")


def test_delete_removes_the_card(site: Site, browser: Browser) -> None:
    page = browser.page
    page.goto(site.url("/"))
    card = page.locator(f'li[data-visit-id="{site.failed.id}"]')
    expect(card).to_have_count(1)
    card.locator("a").click()
    expect(page).to_have_url(site.url(f"/visits/{site.failed.id}"))
    page.locator("#delete-visit").click()
    dialog = page.locator("#delete-dialog")
    expect(dialog).to_be_visible()
    page.locator("#confirm-delete").click()
    expect(page).to_have_url(site.url("/"))
    expect(page.locator("#visit-list .card").first).to_be_visible()
    expect(card).to_have_count(0)
    page.reload()
    expect(page.locator("#visit-list .card")).to_have_count(30)
    expect(card).to_have_count(0)
    detail = page.request.get(site.url(f"/api/visits/{site.failed.id}"))
    assert detail.status == 404


def test_delete_of_a_busy_visit_is_explained(site: Site, browser: Browser) -> None:
    page = browser.page
    page.goto(site.url(f"/visits/{site.busy.id}"))
    expect(page.locator("main")).to_contain_text("still being processed")
    page.locator("#delete-visit").click()
    page.locator("#confirm-delete").click()
    message = page.locator("#delete-dialog .notice")
    expect(message).to_contain_text("can't be deleted yet")
    expect(page.locator("#delete-dialog")).to_be_visible()
    page.locator("#delete-dialog button", has_text="Cancel").click()
    expect(page.locator("#delete-dialog")).to_be_hidden()


def test_plates_page_shows_fixture_numbers(site: Site, browser: Browser) -> None:
    page = browser.page
    page.goto(site.url("/plates"))
    expect(page.locator("#stat-visits .value")).to_have_text("33")
    expect(page.locator("#stat-with-plate .value")).to_have_text("12")
    expect(page.locator("#stat-share .value")).to_have_text("36%")
    gate = page.locator('tr[data-camera="gate"] td')
    expect(gate).to_have_text([re.compile(r"Gate\s*Outgoing"), "66", "12", "18%"])
    porch = page.locator('tr[data-camera="porch"] td')
    expect(porch.nth(3)).to_have_text("—")
    top = page.locator("table[aria-label='Most seen plates'] tbody tr")
    expect(top.first).to_have_attribute("data-plate", "ABC123")
    expect(top.first.locator("td").nth(1)).to_have_text("12")
    repeat = page.locator(
        "table[aria-label='Consistency of repeat plates'] tr[data-plate='ABC123']"
    )
    expect(repeat).to_contain_text("0 of 12")
    expect(repeat).to_contain_text("12 of 24")
    expect(repeat).to_contain_text("50%")


# -- C12b acceptance 2: replay from the web app ------------------------------------------


def test_replay_preview_then_replay_links_the_replayed_visit(site: Site, browser: Browser) -> None:
    page = browser.page
    stub = site.worker
    assert stub is not None
    secret = REQUIRED_ENV["PV_WEBHOOK_SECRET"]
    page.goto(site.url("/"))
    page.locator(".tabs a", has_text="Replay").click()
    expect(page).to_have_url(site.url("/replay"))
    expect(page.locator('.tabs a[aria-current="page"]')).to_have_text("Replay")
    expect(page.locator("main")).to_contain_text("America/New_York")
    boxes = page.locator("#replay-cameras input[type=checkbox]")
    expect(boxes).to_have_count(5)
    for i in range(5):
        expect(boxes.nth(i)).to_be_checked()
    expect(page.locator("#replay-from")).to_have_value(re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d$"))

    page.locator("#replay-from").fill(REPLAY_FROM)
    page.locator("#replay-to").fill(REPLAY_TO)
    page.locator("#replay-camera-circle").uncheck()

    # Preview: a dry run that lists the detections and feeds nothing.
    page.locator("#replay-preview").click()
    summary = page.locator("#replay-summary")
    expect(summary).to_contain_text("would feed 2 detections")
    expect(summary).to_contain_text("Nothing was fed")
    detections = page.locator("#replay-detections li")
    expect(detections).to_have_count(2)
    expect(detections.nth(0)).to_contain_text(re.compile(r"2:05:00\sPM"))  # New York time
    expect(detections.nth(0)).to_contain_text("Gate")
    expect(detections.nth(0)).to_contain_text("Vehicle, License plate")
    expect(detections.nth(1)).to_contain_text("Driveway")
    expect(page.locator("#replay-visits")).to_have_count(0)
    assert len(stub.requests) == 1
    request = stub.requests[0]
    assert str(request.url) == f"http://worker:8080/admin/replay/{secret}"
    assert json.loads(request.content) == {
        "from": to_iso_z(_REPLAY_START),
        "to": to_iso_z(_REPLAY_START + timedelta(minutes=30)),
        "cameras": ["gate", "driveway", "porch", "garage"],
        "dry_run": True,
    }
    assert_no_horizontal_scroll(page, "replay preview")

    # Replay: the answer, then a link to the replayed visit once it is listed.
    page.locator("#replay-run").click()
    expect(summary).to_contain_text("Fed 2 detections")
    expect(page.locator("#replay-wait")).to_be_visible()
    assert len(stub.requests) == 2
    assert json.loads(stub.requests[1].content)["dry_run"] is False
    assert stub.replayed is not None
    link = page.locator("#replay-visits a")
    expect(link).to_have_attribute("href", f"/visits/{stub.replayed.id}", timeout=TIMEOUT_MS)
    expect(link).to_have_count(1)
    expect(page.locator("#replay-visits")).to_contain_text("Ready")
    assert secret not in page.content()
    assert_no_horizontal_scroll(page, "replay result")

    link.click()
    expect(page).to_have_url(site.url(f"/visits/{stub.replayed.id}"))
    expect(page.locator(".visit-head .badge-replay")).to_have_text("Replay")


# -- acceptance 2 ----------------------------------------------------------------------

PUSH_AND_READ = """async (payload) => {
  self.dispatchEvent(new PushEvent("push", { data: JSON.stringify(payload) }));
  for (let i = 0; i < 100; i += 1) {
    const found = await self.registration.getNotifications({ tag: payload.tag });
    if (found.length) {
      const n = found[0];
      return { title: n.title, body: n.body, tag: n.tag, image: n.image, data: n.data };
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return null;
}"""

CLICK = """async (tag) => {
  const [notification] = await self.registration.getNotifications({ tag });
  if (!notification) return { error: "no notification" };
  const urls = [];
  const original = Clients.prototype.openWindow;
  Clients.prototype.openWindow = function (url) {
    urls.push(String(url));
    return original.call(this, url).catch(() => null);
  };
  try {
    self.dispatchEvent(new NotificationEvent("notificationclick", { notification }));
    for (let i = 0; i < 100 && urls.length === 0; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
  } finally {
    Clients.prototype.openWindow = original;
  }
  const left = await self.registration.getNotifications({ tag });
  return { urls, remaining: left.length };
}"""


def test_push_shows_notification_and_click_opens_visit(site: Site, browser: Browser) -> None:
    page = browser.page
    page.goto(site.url("/"))
    worker = wait_for_worker(browser)
    vid = site.newest.id
    payload = {
        "title": "Visit at 2:14 PM",
        "body": "Gate, Driveway, Porch · 4 min · Plates ABC123, XYZ789",
        "url": f"/visits/{vid}",
        "image": f"/media/{vid}/poster.jpg",
        "tag": vid,
    }
    shown = worker.evaluate(PUSH_AND_READ, payload)
    assert shown is not None, "no notification was shown"
    assert shown["title"] == payload["title"]
    assert shown["tag"] == vid
    assert shown["body"] == payload["body"]
    assert shown["data"] == {"url": f"/visits/{vid}"}
    assert str(shown["image"]).endswith(f"/media/{vid}/poster.jpg")

    clicked = worker.evaluate(CLICK, vid)
    assert clicked.get("error") is None, clicked
    assert clicked["urls"] == [site.url(f"/visits/{vid}")]
    assert clicked["remaining"] == 0, "the notification was not closed"
    # Chromium may refuse openWindow for a synthetic click; if it opened one, it is the visit.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and len(browser.context.pages) < 2:
        time.sleep(0.1)
    for other in browser.context.pages[1:]:
        other.wait_for_load_state()
        assert other.url == site.url(f"/visits/{vid}")


def test_test_payload_without_image(site: Site, browser: Browser) -> None:
    browser.page.goto(site.url("/settings"))
    worker = wait_for_worker(browser)
    payload = {
        "title": "Protect Visits",
        "body": "Test notification: notifications work on this device.",
        "url": "/settings",
        "tag": "protect-visits-test",
    }
    shown = worker.evaluate(PUSH_AND_READ, payload)
    assert shown is not None
    assert shown["title"] == "Protect Visits" and shown["tag"] == "protect-visits-test"
    assert not shown["image"]
    expect(browser.page.locator("#push-status")).to_contain_text("Notifications are off")
    expect(browser.page.locator("#push-enable")).to_be_visible()


# -- acceptance 3 ----------------------------------------------------------------------


def test_installable(site: Site, browser: Browser) -> None:
    page = browser.page
    page.goto(site.url("/"))
    wait_for_worker(browser)
    page.reload()  # now controlled by the service worker
    assert page.evaluate("() => Boolean(navigator.serviceWorker.controller)")
    cdp = browser.context.new_cdp_session(page)
    errors: list[Any] = ["not checked"]
    deadline = time.monotonic() + 15
    while errors and time.monotonic() < deadline:
        errors = cdp.send("Page.getInstallabilityErrors")["installabilityErrors"]
        if errors:
            time.sleep(0.5)
    assert errors == []
    manifest = cdp.send("Page.getAppManifest")
    critical = [e for e in manifest.get("errors", []) if e.get("critical")]
    assert not critical, manifest.get("errors")
    assert manifest["url"] == site.url("/manifest.webmanifest")
    # The shell is cached; API and media responses are not.
    cached = page.evaluate(
        """async () => {
          const keys = [];
          for (const name of await caches.keys()) {
            const cache = await caches.open(name);
            for (const request of await cache.keys()) keys.push(new URL(request.url).pathname);
          }
          return keys;
        }"""
    )
    assert "/js/app.js" in cached
    assert not [k for k in cached if k.startswith(("/api/", "/media/"))], cached


# -- acceptance 4 ----------------------------------------------------------------------


def assert_no_horizontal_scroll(page: Page, where: str) -> None:
    sizes = page.evaluate(
        "() => [document.documentElement.scrollWidth, document.documentElement.clientWidth,"
        " document.body.scrollWidth, window.innerWidth]"
    )
    scroll_width, client_width, body_width, inner = sizes
    assert client_width <= inner == VIEWPORT["width"], (where, sizes)
    assert scroll_width <= client_width and body_width <= client_width, (where, sizes)


def test_no_horizontal_scroll_at_360(site: Site, browser: Browser) -> None:
    page = browser.page
    pages = {
        "/": "#visit-list .card",
        f"/visits/{site.newest.id}": "#timeline .tl-row",
        f"/visits/{site.failed.id}": "#plates",
        f"/visits/{site.busy.id}": "#delete-visit",
        "/visits/01JZZZZZZZZZZZZZZZZZZZZZZZ": "text=Visit not found",
        "/plates": "#stat-visits",
        "/settings": "#push-status",
        "/replay": "#replay-run",
    }
    for path, ready in pages.items():
        page.goto(site.url(path))
        page.locator(ready).first.wait_for()
        page.wait_for_load_state("networkidle")
        assert_no_horizontal_scroll(page, path)
    page.goto(site.url(f"/visits/{site.newest.id}"))
    page.locator("#delete-visit").click()
    expect(page.locator("#delete-dialog")).to_be_visible()
    assert_no_horizontal_scroll(page, "delete dialog")
