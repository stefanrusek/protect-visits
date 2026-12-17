# protect-visits specification (v1)

Status: draft for review, open questions answered · 2026-12-17

protect-visits turns UniFi Protect's per-camera vehicle detections into one video per **visit**: every in-scope camera that saw the visitor, combined into a time-synced grid video and a cut-between-cameras sequence video. Videos land on the NAS, are browsed on a private website behind Cloudflare Access, and each finished visit sends one Web Push notification. Every visit is annotated with any license plates Protect read, so plate reliability can be judged before plates are ever used for filtering.

This document is the input to an unattended implementation pipeline. Section 5 splits the work into chunks that are each buildable and testable on their own. Section 7 records Stefan's decisions and the two inputs still needed at deploy time. Implementers must not invent values beyond what this document states.

---

## 1. Scope

### 1.1 Goals (v1)

1. Group detections from all in-scope cameras into one visit, using Protect's own detection start and end times.
2. Export the footage for each visit from Protect and render two MP4s: a **grid** (all cameras at once, time-synced) and a **sequence** (cuts to whichever camera is seeing the action).
3. Store videos and metadata on the NAS, forever, until deleted from the website.
4. Serve a private, mobile-friendly website (installable PWA on Android) listing visits, playing either video, showing plate reads, and deleting visits.
5. Send one Web Push notification per finished visit, linking to that visit.
6. Annotate each visit with every plate read, and show a plate-reliability page.

### 1.2 Non-goals (v1)

- No filtering of Stefan's own cars. Their trips are recorded like any other.
- No automatic deletion or retention policy. Delete is manual, from the website.
- No instant "someone arrived" alert. Protect's own notifications keep doing that.
- No audio in rendered videos.
- No multi-user accounts inside the app. Cloudflare Access is the only gate.
- No live view.

### 1.3 Fixed facts

| Item | Value |
| --- | --- |
| Protect host | UniFi UNVR, Protect 7.4.118, at 192.168.1.4 |
| Docker host | Dell PowerEdge, docker compose, at 192.168.1.5 on the main LAN; it reaches the NAS over a separate direct link |
| Output storage | NAS at 10.100.0.5 (direct link), NFSv4, mounted by Docker as a named NFS volume; files owned by UID/GID 1032 |
| Site hostname | `cameras.windsor.rusek.org` |
| Default in-scope cameras | gate, driveway, circle, porch, garage (configurable) |
| Public access | Cloudflare Tunnel + Cloudflare Access (Zero Trust) |
| Notifications | Web Push (VAPID) from the website's service worker |

---

## 2. Architecture

```
            UNVR (Protect 7.4.118)
   Alarm Manager ──HTTP POST──▶ worker:8080/hooks/protect/<secret>
   private API  ◀── get_event / get_events / video/export ── worker
                                     │
                                     ├─ grouper ─▶ visit closed
                                     ├─ exporter ─▶ clips on NAS
                                     ├─ renderer (ffmpeg) ─▶ grid.mp4, sequence.mp4, poster.jpg
                                     └─ notifier ─▶ Web Push service ─▶ phone
                                     │
                       SQLite (local volume, shared)   /data (NAS)
                                     │                     │
                                   web:8000  ◀─────────────┘
                                     ▲
                       cloudflared (Tunnel) ◀── Cloudflare Access ◀── browser / PWA
```

### 2.1 Containers

| Container | Image | Responsibilities | Ports |
| --- | --- | --- | --- |
| `worker` | `protect-visits` (Python 3.12 + ffmpeg) run as `protect-visits worker` | webhook receiver, grouper, reconciler, exporter, renderer, notifier, job runner | 8080 published on the LAN only, for the UNVR |
| `web` | same image, run as `protect-visits web` | website, JSON API, media streaming, push subscriptions, delete | 8000, not published; reached only by `cloudflared` |
| `cloudflared` | `cloudflare/cloudflared` | tunnel to `web:8000` | none |

One image, two entrypoints, one Python package (`protect_visits`). This keeps models and DB access shared.

### 2.2 Storage

- **Media and durable record**: NAS mounted into both app containers at `/data`.
- **Catalog**: SQLite in WAL mode at `/state/protect-visits.sqlite` on a local Docker volume (`state`) shared by `worker` and `web`. SQLite is not put on the NAS because network filesystems break SQLite locking.
- The catalog can be rebuilt from the `visit.json` files on the NAS (`protect-visits reindex`), so losing the local volume loses no visits.

Directory layout on the NAS (times in UTC for paths):

```
/data/visits/YYYY/MM/DD/<visit_id>/
    visit.json          # durable record, schema in 4.3
    grid.mp4
    sequence.mp4
    poster.jpg          # 640px-wide frame from the grid, used in lists
    clips/<camera_key>.mp4   # raw exports from Protect, kept for re-rendering
```

`visit_id` is a ULID (sortable by time).

---

## 3. Protect integration findings

These were checked against the `uiprotect` Python library (version 25.9.2, the library Home Assistant uses) and Ubiquiti's help article on Alarm Manager webhooks. Implementers must still confirm items marked "verify on the UNVR" during chunk C1's live check.

### 3.1 Clip export needs a local Protect user (private API)

- `uiprotect` exports video with `ProtectApiClient.get_camera_video(camera_id, start, end, channel_index=0, output_file=...)`, which calls the private endpoint `video/export`. Start and end are approximate, within a few seconds.
- The official API-key ("public"/integration v1) API exposes snapshots and RTSPS streams but **no recorded-video export**, and per the library's docs it does **not expose plate text**.
- Decision: the worker logs in with a **local-only Protect user** (no Ubiquiti cloud account, no MFA) using username and password, with Protect's **View Only** role.
- If `check-protect` shows that View Only cannot export (`video/export` refused), raise the role one step at a time until export works, and record the role that worked in the README. There is no API-key fallback for export.

### 3.2 Alarm Manager webhook

- Protect's Alarm Manager can call a custom webhook. With **HTTP POST** it sends JSON like:

```json
{
  "alarm": {
    "name": "protect-visits",
    "sources": [{"device": "<camera id>", "type": "include"}],
    "conditions": [{"condition": {"source": "vehicle", "type": "is"}}],
    "triggers": [
      {"device": "<camera id>", "eventId": "<event id>", "key": "vehicle",
       "zones": {"line": [], "loiter": [], "zone": [1]}}
    ]
  },
  "timestamp": 1739524761139
}
```

- The webhook carries **no detection end time**. It fires at detection start. So the webhook is a *trigger*; start and end times come from looking the event up with `get_event(eventId)`.
- Ubiquiti documents custom headers for GET webhooks only, so the shared secret goes in the URL path (`/hooks/protect/<secret>`). A matching `X-Protect-Visits-Token` header is also accepted if present.
- Field names above come from a user-posted example and the help article, not a formal schema. Parsing must be tolerant: unknown fields ignored, missing `eventId` handled (see C2).

### 3.3 Events, times and plates (private API)

`get_event(event_id)` and `get_events_raw(start=, end=, types=, smart_detect_types=)` return events with:

| Field | Meaning |
| --- | --- |
| `id` | event id (matches the webhook's `eventId`) |
| `type` | `smartDetectZone`, `smartDetectLine`, etc. |
| `start` | detection start (UTC) |
| `end` | detection end, `null` while the detection is ongoing |
| `camera_id` | Protect camera id |
| `smart_detect_types` | e.g. `vehicle`, `person`, `licensePlate` |
| `metadata.detected_thumbnails[]` | per-object reads: `type`, `name`, `confidence`, `clock_best_wall`, `group.matched_name`, `attributes` |

Plate reads come from `metadata.detected_thumbnails` entries whose `name` is set and whose `type` is `vehicle` or `licensePlate`; `group.matched_name` is the label Protect matched the plate to, if any. All five cameras can read plates, but each only in certain directions and not at every angle (see `plate_direction` in 4.1), so plate reads will be partial by design. Verify on the UNVR that a real plate read appears in these fields; if it appears elsewhere in `event.raw`, C1 updates `extract_plate_reads` and its fixtures, and nothing else changes.

---

## 4. Shared contracts

These are owned by chunk C0. Every other chunk depends on them and must not redefine them.

### 4.1 Configuration

One YAML file at `/config/protect-visits.yaml`, with secrets from environment variables (`${VAR}` expansion). Validated with pydantic at startup; invalid config exits non-zero with a message naming the bad key.

```yaml
protect:
  host: 192.168.1.4            # UNVR address
  port: 443
  username: ${PROTECT_USERNAME}
  password: ${PROTECT_PASSWORD}
  verify_ssl: false            # UNVR uses a self-signed certificate

cameras:                        # in-scope cameras; key = short name used in paths and UI
  - key: gate
    name: Gate                 # display name
    protect_name: Gate         # matched to Protect's camera name at startup (case-insensitive)
    order: 1                   # grid position and tie-break order
    person_starts_visit: true  # a person alone at the gate is rare and worth recording
    plate_direction: outgoing  # hint only: which way vehicles face this camera for plate reads
  - {key: driveway, name: Driveway, protect_name: Driveway, order: 2, person_starts_visit: false, plate_direction: incoming}
  - {key: circle,   name: Circle,   protect_name: Circle,   order: 3, person_starts_visit: false, plate_direction: unknown}
  - {key: porch,    name: Porch,    protect_name: Porch,    order: 4, person_starts_visit: false, plate_direction: unknown}
  - {key: garage,   name: Garage,   protect_name: Garage,   order: 5, person_starts_visit: false, plate_direction: outgoing}
  # person_starts_visit defaults to false; plate_direction is one of incoming | outgoing | both | unknown (default unknown)

visits:
  start_types: [vehicle]           # detection types that open a visit on any in-scope camera
  extend_types: [vehicle, person]  # detection types that keep an open visit going
  quiet_seconds: 30                # close this long after every detection has ended
  max_visit_minutes: 15            # hard cap
  event_poll_seconds: 3            # how often open events are re-read for their end time
  reconcile_seconds: 60            # how often recent events are listed to catch missed webhooks
  reconcile_lookback_minutes: 20

export:
  pre_roll_seconds: 5
  post_roll_seconds: 5
  settle_seconds: 15               # wait after close before exporting, so Protect has written footage
  concurrency: 2                   # simultaneous exports from the UNVR
  retries: 3
  retry_backoff_seconds: [10, 30, 90]

render:
  grid_width: 1920
  grid_height: 1080
  sequence_width: 1920
  sequence_height: 1080
  fps: 15
  crf: 23
  preset: veryfast
  min_shot_seconds: 2.0
  gap_hold_seconds: 2.0
  gap_skip_seconds: 3.0
  overlay_font: /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf
  timezone: America/New_York       # for burned-in clock text and UI

webhook:
  listen: 0.0.0.0:8080
  secret: ${WEBHOOK_SECRET}        # at least 32 characters

web:
  listen: 0.0.0.0:8000
  public_base_url: https://cameras.windsor.rusek.org
  access:
    enforce_jwt: true              # verify Cf-Access-Jwt-Assertion on every request
    team_domain: ${CF_ACCESS_TEAM_DOMAIN}       # e.g. <team>.cloudflareaccess.com, filled in at deploy
    audience: ${CF_ACCESS_AUD}

push:
  vapid_public_key: ${VAPID_PUBLIC_KEY}
  vapid_private_key: ${VAPID_PRIVATE_KEY}
  vapid_subject: mailto:${VAPID_CONTACT}

paths:
  data_dir: /data
  state_db: /state/protect-visits.sqlite
```

### 4.2 Domain types (Python, `protect_visits.models`)

```python
class DetectionSignal(BaseModel):     # from webhook or reconciler
    camera_protect_id: str
    event_id: str | None
    kind: str                          # "vehicle", "person", "licensePlate", ...
    received_at: datetime              # UTC
    source: Literal["webhook", "reconcile"]

class Detection(BaseModel):            # resolved from Protect
    event_id: str
    camera_key: str
    types: list[str]
    start: datetime                    # UTC
    end: datetime | None               # None while ongoing

class PlateRead(BaseModel):
    plate: str                         # normalized: upper-case, spaces and dashes removed
    raw: str                           # as Protect reported it
    camera_key: str
    event_id: str
    at: datetime | None
    confidence: int | None
    matched_name: str | None
    direction_hint: str                # copied from the camera's plate_direction at read time

class Visit(BaseModel):
    id: str                            # ULID
    state: VisitState
    opened_at: datetime                # first detection start
    closed_at: datetime | None         # moment the grouper closed it
    start: datetime                    # earliest detection start
    end: datetime | None               # latest detection end (or cap time)
    capped: bool
    detections: list[Detection]
    plates: list[PlateRead]
    error: str | None

class VisitState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"          # grouped, waiting for settle_seconds
    EXPORTING = "exporting"
    RENDERING = "rendering"
    READY = "ready"
    FAILED = "failed"
```

### 4.3 `visit.json` (durable record on the NAS)

`Visit` serialized as JSON, plus:

```json
{
  "schema": 1,
  "cameras": [{"key": "gate", "name": "Gate", "clip": "clips/gate.mp4",
               "clip_start": "...", "clip_end": "..."}],
  "outputs": {"grid": "grid.mp4", "sequence": "sequence.mp4", "poster": "poster.jpg"},
  "window": {"start": "...", "end": "..."},
  "sequence_plan": [{"camera_key": "gate", "start": "...", "end": "..."}],
  "rendered_at": "...",
  "app_version": "..."
}
```

All times ISO 8601 UTC with `Z`.

### 4.4 Database schema (SQLite, migrations owned by C0)

- `visits(id TEXT PK, state TEXT, start TEXT, end TEXT, opened_at TEXT, closed_at TEXT, capped INT, dir TEXT, cameras TEXT /*csv keys*/, plate_count INT, has_plate INT, error TEXT, created_at TEXT, updated_at TEXT)`; index on `start DESC`.
- `detections(event_id TEXT, visit_id TEXT FK, camera_key TEXT, types TEXT, start TEXT, end TEXT, PRIMARY KEY(event_id))`.
- `plates(id INTEGER PK, visit_id TEXT FK, plate TEXT, raw TEXT, camera_key TEXT, event_id TEXT, at TEXT, confidence INT, matched_name TEXT, direction_hint TEXT)`; index on `plate`.
- `jobs(visit_id TEXT PK, stage TEXT, attempts INT, next_attempt_at TEXT, last_error TEXT)`.
- `push_subscriptions(id INTEGER PK, endpoint TEXT UNIQUE, p256dh TEXT, auth TEXT, user_agent TEXT, created_at TEXT, last_ok_at TEXT)`.
- `grouper_state(key TEXT PK, value TEXT)` for crash recovery of the open visit.
- `schema_version(version INT)`.

Foreign keys cascade on visit delete.

### 4.5 Protect gateway interface (implemented by C1, faked everywhere else)

```python
class ProtectGateway(Protocol):
    async def connect(self) -> None: ...
    async def list_cameras(self) -> list[ProtectCamera]          # id, name
    async def get_event(self, event_id: str) -> Detection | None # None if not found
    async def list_events(self, start: datetime, end: datetime,
                          camera_ids: set[str]) -> list[Detection]
    async def get_plate_reads(self, event_id: str) -> list[PlateRead]
    async def export_clip(self, camera_protect_id: str, start: datetime,
                          end: datetime, dest: Path) -> None     # raises ExportError
```

`FakeProtectGateway` (in `protect_visits.testing`) is scripted from a list of detections over time and writes synthetic MP4s with ffmpeg `testsrc`, with the camera name and clock burned in for people, and a solid color band whose color encodes the wall-clock second for tests, so render tests can check time alignment by sampling pixels instead of OCR.

---

## 5. Implementation chunks

Each chunk lists what it owns, its interface, and acceptance criteria that its own tests must prove. "Done" means: code, unit tests passing in CI (`pytest`), type-check clean (`mypy --strict` on the package), and lint clean (`ruff`). No chunk may change another chunk's public interface; a needed change goes back to the spec.

Build order: C0 → {C1, C2, C5, C8} in parallel → C3 → C4 → C6 → C7 → C9 → C10 → C11.

### C0. Project skeleton, config, models, database

Owns: repo layout (`src/protect_visits/`, `tests/`, `pyproject.toml` with uv or pip-tools lock), CLI entrypoint `protect-visits` with subcommands `worker`, `web`, `reindex`, `vapid-keys`, `check-protect`; config loading (4.1); models (4.2); `visit.json` read and write (4.3); DB schema and migrations (4.4); structured JSON logging; CI workflow running ruff, mypy and pytest.

Acceptance:
1. Example config in 4.1 loads; each required key removed in turn fails with a message naming that key.
2. `${VAR}` expansion works; an unset referenced variable is a startup error.
3. Migrations create the schema on an empty DB and are idempotent on a second run.
4. `Visit` round-trips through `visit.json` and through the DB without loss.
5. `protect-visits vapid-keys` prints a new public/private key pair in the env-var format.
6. `protect-visits reindex` rebuilds the `visits`, `detections` and `plates` tables from `visit.json` files under a test data dir.

### C1. Protect gateway (uiprotect)

Owns: `UiprotectGateway` implementing 4.5 with a local-user login; camera name to id mapping and startup validation (every configured `protect_name` must exist, else startup error listing the Protect camera names); `extract_plate_reads(event_raw, camera)` (3.3) with normalization and `direction_hint` copied from the camera's config; `protect-visits check-protect` command; the `FakeProtectGateway`.

Rules:
- Re-authenticate transparently on 401.
- `export_clip` streams to `dest.with_suffix(".part")` with `output_file`, then renames; a zero-byte or ffprobe-unreadable file raises `ExportError`.
- `list_events` asks only for smart-detect events on the given cameras.

Acceptance:
1. With recorded JSON fixtures of Protect event payloads (vehicle with plate, vehicle without plate, person, ongoing with `end: null`), `get_event` and `extract_plate_reads` return the expected models. Fixtures are committed under `tests/fixtures/protect/`.
2. Plate normalization: `"abc-123"` and `"ABC 123"` both become `"ABC123"`; `raw` keeps the original.
3. Camera mapping fails clearly when a configured camera is missing.
4. `check-protect` (manual, against the real UNVR, documented in the README): logs in, lists cameras, maps the five configured cameras, fetches the last vehicle event, prints any plate reads, and exports a 10-second clip from the gate camera to a temp file. Its output is pasted into the PR that closes C1, and any field-path differences found are fixed in `extract_plate_reads` and the fixtures before merge.

### C2. Webhook receiver

Owns: HTTP server in the worker (FastAPI + uvicorn) with `POST /hooks/protect/{secret}` and `GET /healthz`; payload parsing into `DetectionSignal`s; hand-off to the grouper's input queue.

Rules:
- Wrong secret: `404` (do not reveal the route). Compare in constant time.
- Body over 64 KB: `413`.
- Each `alarm.triggers[]` entry becomes one signal. Triggers for cameras not in scope are dropped. A trigger with no `eventId` still produces a signal (`event_id=None`).
- If `triggers` is missing or empty, one signal per `alarm.sources[].device` with `kind` taken from `alarm.conditions[0].condition.source` if present, else `"unknown"`.
- Respond `204` within 100 ms; never wait on Protect.
- Log every accepted webhook at info with camera key, kind and event id.

Acceptance:
1. The example in 3.2 yields one signal with the right camera, kind and event id.
2. Multiple triggers yield multiple signals; out-of-scope cameras are dropped.
3. Malformed JSON gives `400`; wrong secret `404`; correct secret in the `X-Protect-Visits-Token` header with a wrong path segment is still `404` (the path is authoritative).
4. A load test of 50 requests per second for 10 seconds keeps every response under 100 ms (test client, in-process).

### C3. Visit grouper and reconciler

Owns: the visit state machine and its runner loop; event polling; the reconciler; crash recovery.

Pure core (no I/O, fully unit-testable): `Grouper` with methods `on_detection(d: Detection, now)`, `tick(now) -> list[Visit]` (returns visits that just closed), `snapshot()` and `restore(snapshot)`.

Rules:
1. A visit **opens**, when no visit is open, on a detection whose types intersect `start_types`, or on a `person` detection from a camera with `person_starts_visit: true` (the gate by default).
2. While a visit is open, any in-scope detection whose types intersect `extend_types` and whose `start` is at or after the visit's `opened_at - quiet_seconds` is **added** to it.
3. The visit is **ongoing** while any of its detections has `end is None`.
4. When nothing is ongoing, the visit **closes** at `max(end of all detections) + quiet_seconds`, unless a new qualifying detection arrives first.
5. **Cap**: at `opened_at + max_visit_minutes` the visit closes with `capped=true` and `end = cap time`, even if detections are ongoing. Detections that were part of a capped visit never open a new visit. A new visit after a cap needs a detection whose `start` is after the cap time.
6. Any other detection that only intersects `extend_types` (e.g., a person at the porch) never opens a visit.
7. Duplicate signals for the same `event_id` are idempotent.
8. A signal with `event_id=None` is resolved by listing events for that camera around `received_at` (±10 s) and taking the newest smart-detect event; if none, the signal is dropped with a warning.

Runner:
- On each signal, call `gateway.get_event` (retry 3 times, 1 s apart; Protect may not have persisted the event yet).
- Every `event_poll_seconds`, re-read each detection with `end is None` until it has an end.
- Every `reconcile_seconds`, `list_events` over the last `reconcile_lookback_minutes` for in-scope cameras and feed unseen detections to the grouper (this catches missed webhooks and makes the worker correct even if the webhook is never configured).
- On close: fetch plate reads for every detection, persist the visit as `closed` with a job row at stage `export`, and clear the persisted open-visit snapshot.
- After every state change, persist `snapshot()` to `grouper_state`; on startup, `restore` it and immediately re-poll open detections.

Acceptance (table-driven tests on the pure core, simulated clock):
1. **UPS scenario**: gate vehicle 0–8 s; driveway vehicle 6–15 s; circle vehicle 14–200 s (parked); porch person 30–150 s; driveway vehicle 205–212 s; gate vehicle 210–218 s. One visit, six detections, closes at 248 s.
2. Two cars 2 minutes apart, each seen 10 s by the gate: two visits.
3. A gap of 29 s between detections joins them; 31 s splits them.
4. A detection ongoing for 20 minutes: visit capped at 15 minutes; later updates to that detection do not open a visit; a fresh detection starting at 16 minutes opens a new one.
5. A person-only detection at the porch opens nothing; the same at the gate opens a visit; a person detection on any camera during an open visit extends it.
6. Duplicate event ids are ignored.
7. Restoring from a snapshot mid-visit and continuing gives the same result as an uninterrupted run.
8. Runner test with `FakeProtectGateway`: a webhook missed for one camera is picked up by the reconciler and lands in the right visit.

### C4. Clip exporter

Owns: the `export` job stage.

Rules:
- Wait until `closed_at + settle_seconds`.
- Window: `window.start = visit.start - pre_roll`, `window.end = visit.end + post_roll`.
- Export the **whole window** for every camera that has at least one detection in the visit (not just its own detection times), so the grid is time-synced by construction. Cameras with no detection are not exported.
- Use at most `export.concurrency` concurrent exports. Each export retries per `export.retries` and `retry_backoff_seconds`.
- After export, probe each clip with ffprobe and record its duration. If a clip is shorter than 80% of the window, keep it but log a warning; the renderer pads it.
- If every export for a visit fails after retries, the visit becomes `failed` with the error recorded; partial success continues with the cameras that worked.
- Move the job to stage `render`.

Acceptance:
1. With the fake gateway, a 3-camera visit produces three clips covering the window, written via `.part` then renamed.
2. Concurrency never exceeds the configured limit (instrumented fake).
3. One camera failing all retries: visit still renders with two cameras, and `visit.json` records the missing camera and its error.
4. All cameras failing: visit `failed`, no render stage.

### C5. Sequence planner (pure function)

Owns: `plan_sequence(detections, window, params) -> list[Shot]` where `Shot(camera_key, start, end)`.

Algorithm:
1. Build the timeline of "active" cameras: a camera is active at time t if any of its detections covers t (`end=None` treated as `window.end`).
2. At each instant, the chosen camera is the active camera whose current detection **started most recently** (this follows the visitor as they move). Ties break by camera `order`.
3. Merge consecutive instants with the same camera into shots.
4. Any shot shorter than `min_shot_seconds` is absorbed into the previous shot (or the next one if it is first).
5. Gaps where no camera is active: a gap of `gap_skip_seconds` or less stays on the previous camera for its whole length. A longer gap stays on the previous camera for `gap_hold_seconds`, and the rest of it is cut out (the sequence jumps forward in time).
6. The first shot starts at `window.start`, using the first camera to become active; the last shot ends at `window.end` or, if the tail is an idle gap, after `gap_hold_seconds`.

Acceptance (table-driven):
1. UPS scenario (C3 test 1) yields gate → driveway → circle → porch → circle → driveway → gate, with the parked-truck stretch shown on the porch while the person is there.
2. Overlapping detections switch to the newer camera.
3. A 1-second flicker on another camera is absorbed.
4. A 60-second idle gap is shortened to `gap_hold_seconds` and the output's total duration reflects the cut.
5. Shots are contiguous in output time and never overlap; every shot's camera has a clip.

### C6. Renderer

Owns: `render_grid`, `render_sequence`, `render_poster`, all with ffmpeg via subprocess (no Python video libraries). Encoding: H.264 (libx264, `crf`, `preset` from config), yuv420p, `fps` from config, no audio, `-movflags +faststart`.

Grid:
- Layout by camera count: 1 → 1×1, 2 → 2×1, 3–4 → 2×2, 5–6 → 3×2 (empty cells black). Tiles keep aspect ratio inside equal cells, ordered by camera `order`.
- Each tile is the camera's clip placed at its offset in the window; footage before a clip starts or after it ends is black with the camera name.
- Overlays: camera name in each tile; a top bar with the local date and running clock (from `render.timezone`) and, if the visit has plates, `Plates: ABC123, XYZ789`.
- Output duration equals the window length within 0.5 s.

Sequence:
- Concatenates the shots from `plan_sequence`, each cut from the camera's clip at the right offset, scaled to the sequence size with letterboxing.
- Overlays: camera name and local clock for the shot's real time, bottom-left. Hard cuts between shots (no transitions in v1).

Poster: a 640-pixel-wide JPEG from the grid at the midpoint of the first detection.

Clip time alignment: assume an exported clip starts at the requested start. C1's live check records how far off real exports are; if consistently more than 1 s, a per-camera `offset_seconds` config is added (spec change, not a silent fix).

Acceptance (using synthetic clips from the fake gateway, which burn in their own clock):
1. Grid for 1, 2, 4 and 5 cameras has the expected resolution and tile count, and duration equals the window ±0.5 s.
2. Sampling the grid at three times, the burned-in clocks in each tile agree within 1 s (checked by sampling each tile's color band, see 4.5).
3. A camera whose clip starts 5 s late shows black for its first 5 s.
4. Sequence duration equals the sum of planned shots ±0.5 s per shot, and the sampled frames come from the planned camera.
5. Poster exists, is a valid JPEG, and is 640 pixels wide.
6. Output plays in Chrome: H.264 High or Main, yuv420p, moov atom at the start (checked with ffprobe).

### C7. Pipeline orchestrator (worker)

Owns: the worker process wiring: starts C2's server, C3's runner, and a job runner that drives `export` → `render` → `notify` stages from the `jobs` table; writes `visit.json` and moves files into the final directory; updates `visits.state`.

Rules:
- Work in `/data/visits/.../<visit_id>.tmp/` and rename to `<visit_id>/` only when `visit.json` is written (atomic visibility to the web app).
- Each stage is retried with backoff up to 3 times; after that the visit is `failed` and stays listed with its error.
- On startup, resume any job not finished.
- A notify failure never fails the visit.
- `GET /healthz` on 8080 reports Protect connectivity, last webhook time, last reconcile time and queue depth.

Acceptance:
1. End-to-end with the fake gateway and real ffmpeg: posting the UPS scenario's webhooks produces one `ready` visit with grid, sequence, poster, clips and a valid `visit.json`, and one push send attempt.
2. Killing the worker during render and restarting finishes the visit without duplicating it.
3. A render failure leaves the visit `failed` with its error, and the next visit still processes.

### C8. Web Push sender

Owns: `send_visit_notification(visit)` using `pywebpush` with VAPID keys from config; subscription storage functions; pruning.

Rules:
- Payload JSON: `{"title": "Visit at 2:14 PM", "body": "Gate, Driveway, Circle, Porch · 4 min · Plate ABC123", "url": "/visits/<id>", "image": "/media/<id>/poster.jpg", "tag": "<visit id>"}`. Under 3 KB.
- Send to every subscription; a `404` or `410` response deletes that subscription; other errors are logged and kept.
- TTL 24 hours, urgency `normal`.

Acceptance:
1. With a mocked push endpoint, every subscription gets one request with a valid VAPID `Authorization` header.
2. `410` deletes the subscription; `500` keeps it and logs.
3. Payload formatting covers 1 camera, 5 cameras, no plates, several plates, and a capped visit ("15+ min").

### C9. Web API and access control

Owns: the `web` FastAPI app (no HTML templating logic beyond serving C10's static files).

Endpoints:

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/visits?before=<id>&limit=30&camera=<key>&has_plate=<bool>` | newest-first list: id, start, duration, cameras, plates, state, poster URL |
| GET | `/api/visits/{id}` | full visit incl. detections, plates, sequence plan, outputs |
| DELETE | `/api/visits/{id}` | deletes files and rows; `409` if state is `open`, `closed`, `exporting` or `rendering` |
| GET | `/api/stats/plates?days=30` | plate-reliability stats (below) |
| POST | `/api/push/subscriptions` | store a subscription (endpoint, keys, user agent) |
| DELETE | `/api/push/subscriptions` | remove by endpoint |
| GET | `/api/push/vapid-public-key` | public key for the browser |
| POST | `/api/push/test` | send a test notification to the calling subscription |
| GET | `/media/{id}/{grid.mp4,sequence.mp4,poster.jpg}` | file streaming with HTTP Range support |
| GET | `/healthz` | liveness (exempt from JWT check, only reachable inside the compose network) |

Plate stats: over visits in the period, the share with at least one plate read; per camera (shown with its `plate_direction` hint), the share of its vehicle detections with a plate read; the most frequent plates with visit counts; and, for plates seen in 2 or more visits, how often each was read the same way (normalized string equal). This is the page Stefan uses to judge whether plates are reliable enough to filter on.

Access control:
- When `enforce_jwt` is true, every request except `/healthz` must carry a valid `Cf-Access-Jwt-Assertion` header, verified against `https://<team_domain>/cdn-cgi/access/certs` (cached, refreshed on unknown `kid`), with the configured audience. Invalid or missing: `403`.
- Media path parameters are validated against the DB; no path built from user input reaches the filesystem.
- Delete removes the visit directory with `shutil.rmtree` only after checking it is under `data_dir/visits/`.

Acceptance:
1. API tests against a seeded DB and data dir cover list paging, filters, detail, delete (including the `409` cases and that files are gone), and stats math on a fixture set with known answers.
2. Range requests return `206` with correct `Content-Range`; a full GET returns `200`.
3. JWT middleware: valid token passes; wrong audience, expired, bad signature and missing header return `403`; tested with a locally generated key set.
4. Path traversal attempts (`../`) return `404`.

### C10. Web UI and PWA

Owns: static frontend under `src/protect_visits/web/static/` (plain HTML, CSS and JavaScript modules; no build step), web app manifest, service worker.

Pages:
- **Visits** (`/`): newest-first list of cards with poster, local date and time, duration, camera chips, plate chips, and state for anything not ready. Infinite scroll via `before=`. Filters: camera, has plate.
- **Visit** (`/visits/<id>`): video player with a Grid / Sequence toggle (Grid default), remembering the last choice in `localStorage`; detection timeline (one row per camera, bars for detections, a marker for each plate read); plate list with camera, direction hint, time and confidence; Delete button with a confirm dialog, then back to the list.
- **Plates** (`/plates`): the stats from `/api/stats/plates`.
- **Settings** (`/settings`): enable or disable notifications on this device (requests permission, subscribes with the VAPID key, posts the subscription), send a test notification, and show whether this device is subscribed.

PWA:
- `manifest.webmanifest` with name "Protect Visits", icons (192, 512, maskable), `display: standalone`, `start_url: /`. The page links it with `crossorigin="use-credentials"` so the fetch carries the Access cookie.
- Service worker: handles `push` (shows notification with title, body, image, tag) and `notificationclick` (focuses an open window on that URL or opens one). It caches only the app shell, never media or API responses.

Acceptance:
1. Playwright tests (Chromium, mobile viewport) against the C9 app with a seeded DB and JWT enforcement off: list renders and pages, toggle switches the video source and is remembered, delete removes the card, plates page shows the fixture numbers.
2. Service worker test: dispatching a synthetic push event shows a notification with the payload's title and tag; clicking it opens `/visits/<id>`.
3. Lighthouse PWA installability checks pass (manifest, service worker, icons).
4. Every page works at 360 px wide without horizontal scrolling.

### C11. Packaging and deployment

Owns: `Dockerfile` (python:3.12-slim + ffmpeg + DejaVu fonts, runs as UID/GID 1032 with `/state` pre-created and owned by 1032 so a new named volume inherits that owner, `HEALTHCHECK`), `docker-compose.yml`, `.env.example`, `config/protect-visits.example.yaml`, and README deployment steps.

Compose:
- Services `worker`, `web`, `cloudflared` as in 2.1; `restart: unless-stopped`.
- `worker` publishes `8080` bound to the PowerEdge's main LAN address (`LAN_IP=192.168.1.5` in `.env.example`), not `0.0.0.0` on all interfaces, so it is not exposed on the direct NAS link.
- `web` publishes nothing; `cloudflared` reaches it on the compose network.
- Volumes: named volume `nasnfs` to `/data` in both app containers; named volume `state` to `/state` in both; config directory read-only to `/config`.
- NAS volume, matching the pattern Stefan uses for his other containers:

```yaml
volumes:
  nasnfs:
    driver_opts:
      type: "nfs"
      o: "addr=${NAS_ADDR:-10.100.0.5},nfsvers=4"
      device: ":${NAS_EXPORT_PATH:-/volume1/docker/protect-visits}"
  state: {}
```

- Both app services run with `user: "1032:1032"` so files on the NAS get the same owner as Stefan's other containers.
- The export path is a `.env` value; the default `/volume1/docker/protect-visits` is to be confirmed by Stefan, and the folder must exist on the NAS before first start.
- `TZ` from `.env`.

README steps (each a short numbered list):
1. Create the local Protect user and role (3.1).
2. Create the Alarm Manager alarm: trigger on vehicle detections on the five cameras and person detections on the five cameras (the worker decides which people open a visit), action Custom Webhook, POST, URL `http://192.168.1.5:8080/hooks/protect/<secret>`.
3. Create the folder `/volume1/docker/protect-visits` on the NAS (or set `NAS_EXPORT_PATH` to another folder) with the same NFS permissions as the other Docker folders; compose mounts it over NFSv4 from 10.100.0.5.
4. Generate VAPID keys with `docker compose run --rm worker protect-visits vapid-keys`.
5. Create the Cloudflare Tunnel and the public hostname `cameras.windsor.rusek.org` pointing to `http://web:8000`; put the tunnel token in `.env`.
6. Create the Cloudflare Access application for that hostname, allow Stefan's and his wife's identities, set a long session duration (for example 1 month) so notification taps don't hit a login page often, and copy the application audience tag into `.env`.
7. `docker compose up -d`; run `check-protect`; open the site; enable notifications in Settings on each phone; install the PWA from Chrome's menu.

Acceptance:
1. `docker compose config` validates with `.env.example`.
2. The image builds in CI; `protect-visits --help` runs in it; ffmpeg and the font exist in it.
3. A CI smoke test brings up `worker` and `web` with the fake gateway (`PROTECT_FAKE=1`, test-only), posts a webhook, and sees a `ready` visit through the web API within 120 seconds.

---

## 6. Cross-cutting rules

- Python 3.12, FastAPI, uvicorn, pydantic v2, uiprotect (pinned), pywebpush, PyJWT with cryptography, python-ulid; SQLite via the standard library. No other runtime dependencies without a spec change.
- All internal times UTC and timezone-aware; local time only for display and burned-in text.
- No secrets in logs. The webhook secret is redacted from access logs.
- Every ffmpeg invocation is built as an argument list (no shell), and its stderr is captured into the job error on failure.
- Tests never contact a real UNVR or real push service; only `check-protect` does, by hand.

---

## 7. Decisions and remaining inputs

### 7.1 Decided (Stefan, 2026-12-17)

| # | Topic | Decision |
| --- | --- | --- |
| 1 | Protect local user role | Start with View Only; raise it only if export is refused (3.1) |
| 2 | License plates | All cameras can read plates, by direction: gate outgoing, driveway incoming, circle unknown, garage outgoing, porch unknown; not every angle works. Recorded per read with camera, time and direction hint; no filtering |
| 3 | NAS access | Docker NFS volume, NFSv4 from 10.100.0.5, export path set in `.env`, files as UID/GID 1032 |
| 4 | Person with no vehicle | A person at the gate starts a visit; elsewhere a person only extends one (`person_starts_visit` per camera) |
| 5 | Hostname | `cameras.windsor.rusek.org`; Access team domain set at deploy |
| 6 | Time zone | America/New_York |
| 7 | Timing | Pre-roll and post-roll 5 s, settle delay 15 s |
| 8 | Idle cameras in the grid | Left out; only cameras that saw something get a tile |

### 7.2 Still needed before deploy (not before building)

- Confirm the NAS export path (default `/volume1/docker/protect-visits`) and create that folder.
- Cloudflare Access team domain and application audience tag, entered in `.env` at deploy.
