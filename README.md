# protect-visits

Turns UniFi Protect's per-camera vehicle detections into one multi-camera video per visit. A delivery truck seen by the gate, driveway, circle, porch and garage cameras becomes a single visit with a time-synced grid video and a cut-between-cameras sequence video, stored on the NAS, browsable on a private website behind Cloudflare Access, with one Web Push notification per finished visit.

Status: specification only. Read [docs/SPEC.md](docs/SPEC.md). No code is written until the spec is approved.

## At a glance

- `worker` container: receives Protect Alarm Manager webhooks, groups detections into visits, exports clips from Protect, renders videos with ffmpeg, sends Web Push.
- `web` container: the website and its API, installable as a PWA.
- `cloudflared` container: exposes `web` through a Cloudflare Tunnel; Cloudflare Access protects it.
- Deployed with docker compose on the PowerEdge. Videos live on the NAS.
