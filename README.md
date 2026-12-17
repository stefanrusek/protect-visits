# protect-visits

Turns UniFi Protect's per-camera vehicle detections into one multi-camera video per visit. A delivery truck seen by the gate, driveway, circle, porch and garage cameras becomes a single visit with a time-synced grid video and a cut-between-cameras sequence video, stored on the NAS, browsable on a private website behind Cloudflare Access, with one Web Push notification per finished visit.

The design is in [docs/SPEC.md](docs/SPEC.md).

## At a glance

- `worker` container: receives Protect Alarm Manager webhooks, groups detections into visits, exports clips from Protect, renders videos with ffmpeg, sends Web Push.
- `web` container: the website and its API, installable as a PWA.
- `cloudflared` container: exposes `web` through a Cloudflare Tunnel; Cloudflare Access protects it.
- One image (`Dockerfile`), built by Portainer from this repo. Videos live on the NAS (`/data`), the catalog on a local Docker volume (`/state`).

## Deploy with Portainer

The stack is a Portainer **Git stack** built from this repo and configured only with stack environment variables. Nothing is pushed to a registry and no config file is mounted.

1. Before deploying:
   1. In Protect, create a local user (no Ubiquiti cloud account, no MFA) with the **View Only** role. If `check-protect` (step 4) shows that export is refused, raise the role one step at a time until it works, and record that role here.
   2. On the NAS, create the folder `/volume1/docker/protect-visits` (or another folder, then set `PV_NAS_EXPORT_PATH`) with the same NFS permissions as the other Docker folders. Docker mounts it; it does not create it.
   3. In Cloudflare Zero Trust, create a Tunnel and copy its token. Add the public hostname `cameras.windsor.rusek.org` with service `http://web:8000`.
   4. Create a Cloudflare Access application for that hostname. Allow Stefan's and his wife's identities, set a long session (for example 1 month) so taps on notifications rarely hit a login page, and copy its AUD tag. The team domain is the same one homeschool-os uses.
   5. Generate a webhook secret, for example `openssl rand -hex 32`.
2. In Portainer: Stacks, Add stack, Repository. URL `https://github.com/stefanrusek/protect-visits`, reference `refs/heads/main`, compose path `docker-compose.yml`. The repo is public, so leave Authentication off.
3. Environment variables: set the required ones (`PV_PROTECT_USERNAME`, `PV_PROTECT_PASSWORD`, `PV_WEBHOOK_SECRET`, `PV_CF_ACCESS_TEAM_DOMAIN`, `PV_CF_ACCESS_AUD`, `PV_CLOUDFLARE_TUNNEL_TOKEN`) and any defaults to change, ideally `PV_BUILD_COMMIT` too. You can also fill in a private copy of `.env.example` and use "Load variables from .env file". The full table is below.
4. Deploy. Then run `protect-visits check-protect` in the worker container's console (see [Check the Protect connection](#check-the-protect-connection)).
5. In Protect's Alarm Manager, create the alarm: vehicle and person detections on the cameras in `PV_CAMERAS`, action Custom Webhook, method POST, URL `http://192.168.1.5:<PV_WEBHOOK_PORT>/hooks/protect/<PV_WEBHOOK_SECRET>` (`18080` unless you changed it).
6. Open the site, enable notifications in Settings on each phone, and install the app from Chrome's menu.
7. Updates: in Portainer, open the stack and press "Pull and redeploy" (the "Re-pull image" option is fine on or off: the app image is always rebuilt from the repo and never pulled), or turn on its GitOps polling. To force a restart with no change, bump `PV_DEPLOY_NONCE`.

The Web Push (VAPID) keys need no setup: when `PV_VAPID_PUBLIC_KEY` and `PV_VAPID_PRIVATE_KEY` are both unset, a key pair is generated on first start and kept in the `state` volume (`/state/vapid-keys.json`), shared by `worker` and `web`. If that volume is removed, new keys are made and each phone must enable notifications again.

## Check the Protect connection

`protect-visits check-protect` logs in as the local Protect user, lists the cameras, matches the configured ones, prints the latest vehicle event with any plate reads, and exports a 10-second test clip to a temporary file. It changes nothing in Protect.

1. In Portainer, open Containers, the stack's `worker` container, Console, and connect with `/bin/sh`.
2. Run `protect-visits check-protect`.
3. Copy the whole output into the pull request that asked for it. It prints no password or secret.

The exit status is 0 when every step passed. If the export step is refused, raise the Protect user's role one step and run it again.

To see exactly what Protect recorded in a window (for example while a truck was parked), add `--events` with a time window instead. It logs in the same way and lists Protect's raw smart detect events of every kind it records there: zone, line and loitering zone, with no filter on what was detected. Add `--motion` to list motion events too. Nothing is fed to the grouper, and nothing in Protect changes.

```sh
protect-visits check-protect --events --from "2026-12-17 13:00" --to "2026-12-17 13:30" --camera circle
```

`--from` and `--to` are local wall-clock time (`PV_TIMEZONE`), seconds optional, at most 6 hours apart, as for replay. `--camera` takes a key from `PV_CAMERAS` and is repeatable; without it every camera is listed, and events on Protect cameras that are not in `PV_CAMERAS` show their Protect name followed by "(not configured)". The output starts with the window and time zone, then has one line per event in start order (local start, local end or `ongoing`, duration in seconds or `-`, camera, type `zone`/`line`/`loiter`/`motion`, the smart detect types or `-`, and the event id), then a count per type:

```text
Protect events from 2026-12-17 13:00:00 to 2026-12-17 13:30:00 (America/New_York), cameras: circle, types: zone, line, loiter
2026-12-17 13:01:00  2026-12-17 13:01:42     42.5  circle  zone    vehicle  6763b2a10000000000000e11
2026-12-17 13:03:00  ongoing                    -  circle  loiter  vehicle  6763b2a10000000000000e12
2 event(s): zone 1, line 0, loiter 1
```

The exit status is 0 when the listing worked (also when it found no events), 1 when login or the listing failed (the message says which), and 2 for bad arguments. `--from`, `--to`, `--camera` and `--motion` only work together with `--events`.

## Test with a past visit

To try the whole pipeline on a visit Protect already recorded (yesterday's delivery, say) instead of waiting for a car, replay its time window from the website:

1. Open the site and tap **Replay** in the top bar.
2. Pick the window: **From** and **To** are local time (`PV_TIMEZONE`), at most 6 hours apart. Untick any camera to leave it out.
3. Tap **Preview**. It lists the detections the replay would feed and how many are already known; nothing is fed.
4. Tap **Replay**. The running worker feeds Protect's detections from that window to the grouper, and the visit then closes, exports, renders and notifies as usual, marked "Replay" in the list and in the notification title. The page waits for it (up to 5 minutes) and links to the replayed visit once it is ready.

A replay is refused while a live visit is open; try again a minute later. Running the same replay twice is harmless: the second run finds nothing new.

Alternatively, from a console: in Portainer, open Containers, the stack's `worker` container, Console, connect with `/bin/sh`, and run:

```sh
protect-visits replay --from "2026-12-16 14:05" --to "2026-12-16 14:20"
```

Seconds are optional; add `--camera gate` (repeatable) to limit the cameras, and `--dry-run` to only list the detections it would feed.

## Environment variables

Required variables have no default; startup fails with a message naming the one that is missing. An empty value counts as unset.

App settings (read by `worker` and `web`):

| Variable | Default | What it does |
| --- | --- | --- |
| `PV_PROTECT_HOST` | `192.168.1.4` | Address of the UNVR. |
| `PV_PROTECT_PORT` | `443` | HTTPS port of the UNVR. |
| `PV_PROTECT_USERNAME` | required | The local Protect user. |
| `PV_PROTECT_PASSWORD` | required | That user's password. |
| `PV_PROTECT_VERIFY_SSL` | `false` | Verify the UNVR's certificate (it is self-signed). |
| `PV_CAMERAS` | `gate:Front Gate:outgoing:person,entrance:Entrance Driveway,driveway:Driveway:incoming,circle:Circle Drive,porch:Front Door,garage:Garage Back:outgoing` | In-scope cameras in grid order, each `key:Protect name[:plate direction][:person]`. |
| `PV_VISIT_START_TYPES` | `vehicle` | Detection types that open a visit. |
| `PV_VISIT_EXTEND_TYPES` | `vehicle,person` | Detection types that keep an open visit going. |
| `PV_VISIT_QUIET_SECONDS` | `30` | Close a visit this long after every detection has ended. |
| `PV_VISIT_MAX_MINUTES` | `15` | Longest possible visit. |
| `PV_EVENT_POLL_SECONDS` | `3` | How often open events are re-read for their end time. |
| `PV_RECONCILE_SECONDS` | `60` | How often recent events are listed to catch missed webhooks. |
| `PV_RECONCILE_LOOKBACK_MINUTES` | `20` | How far back that listing looks. |
| `PV_EXPORT_PRE_ROLL_SECONDS` | `5` | Footage kept before the first detection. |
| `PV_EXPORT_POST_ROLL_SECONDS` | `5` | Footage kept after the last detection. |
| `PV_EXPORT_SETTLE_SECONDS` | `15` | Wait after a visit closes before exporting. |
| `PV_EXPORT_CONCURRENCY` | `2` | Simultaneous exports from the UNVR. |
| `PV_EXPORT_RETRIES` | `3` | Export retries per camera after the first attempt. |
| `PV_EXPORT_RETRY_BACKOFF_SECONDS` | `10,30,90` | Waits before each export retry. |
| `PV_RENDER_WIDTH` | `1920` | Width of both rendered videos. |
| `PV_RENDER_HEIGHT` | `1080` | Height of both rendered videos. |
| `PV_RENDER_FPS` | `15` | Frame rate of the rendered videos. |
| `PV_RENDER_CRF` | `23` | x264 quality (lower is better and larger). |
| `PV_RENDER_PRESET` | `veryfast` | x264 speed preset. |
| `PV_MIN_SHOT_SECONDS` | `2.0` | Shortest shot in the sequence video. |
| `PV_GAP_HOLD_SECONDS` | `2.0` | How long a long idle gap stays on the last camera before it is cut. |
| `PV_GAP_SKIP_SECONDS` | `3.0` | Idle gaps up to this long are kept whole in the sequence video. |
| `PV_TIMEZONE` | `America/New_York` | Time zone of burned-in clocks and the website, and the containers' `TZ`. |
| `PV_WEBHOOK_SECRET` | required | Secret in the webhook URL, at least 32 characters. |
| `PV_PUBLIC_BASE_URL` | `https://cameras.windsor.rusek.org` | The site's public address, used in notification links. |
| `PV_WORKER_URL` | `http://worker:8080` | Where the web app reaches the worker for the Replay page (the compose service name; nothing is published). |
| `PV_CF_ACCESS_ENFORCE` | `true` | Verify the Cloudflare Access token on every request. |
| `PV_CF_ACCESS_TEAM_DOMAIN` | required when enforcing | Access team domain, `<team>.cloudflareaccess.com`. |
| `PV_CF_ACCESS_AUD` | required when enforcing | AUD tag of the Access application. |
| `PV_CF_ACCESS_JWKS_URL` | blank: `https://<team domain>/cdn-cgi/access/certs` | Where the Access signing keys are fetched from. |
| `PV_VAPID_PUBLIC_KEY` | blank: generated | Web Push public key; set both keys or neither. |
| `PV_VAPID_PRIVATE_KEY` | blank: generated | Web Push private key. |
| `PV_VAPID_SUBJECT` | blank: `PV_PUBLIC_BASE_URL` | Web Push contact, `https://` or `mailto:`. |
| `PV_LOG_LEVEL` | `info` | Log level: debug, info, warning, error or critical. |

Deployment (read only by `docker-compose.yml`):

| Variable | Default | What it does |
| --- | --- | --- |
| `PV_CLOUDFLARE_TUNNEL_TOKEN` | required | Token of the Cloudflare Tunnel, for `cloudflared`. |
| `PV_LAN_IP` | `192.168.1.5` | Host address the webhook port is bound to (the main LAN, not the NAS link). |
| `PV_WEBHOOK_PORT` | `18080` | Host port for the webhook (the container listens on 8080). |
| `PV_NAS_ADDR` | `10.100.0.5` | NFS server on the direct link. |
| `PV_NAS_EXPORT_PATH` | `/volume1/docker/protect-visits` | NFS export path; the folder must exist. |
| `PV_UID` | `1032` | User the app containers run as (also a build argument). |
| `PV_GID` | `1032` | Group the app containers run as (also a build argument). |
| `PV_BUILD_COMMIT` | `unknown` | Commit stamped into the image, shown by `/healthz` and `protect-visits --version`. |
| `PV_DEPLOY_NONCE` | `0` | Change it and redeploy to recreate the containers. |

## Development

```
uv sync --extra dev
uv run pytest
uv run ruff check . && uv run mypy --strict src/protect_visits tests
```

For a local stack, copy `.env.example` to `.env` (git-ignored), fill in the required values and run `docker compose up -d --build`. The NFS volume needs the NAS; CI's smoke test (`.github/smoke/`) swaps it for a local volume and runs the worker with a fake Protect.
