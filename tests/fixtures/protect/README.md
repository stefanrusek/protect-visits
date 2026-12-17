# Protect private-API fixtures

These JSON files are **reconstructed, not recorded**. They follow the shape of
UniFi Protect's private API (`/proxy/protect/api/...`) as modelled by
`uiprotect` 25.9.2 (`Event`, `EventMetadata`, `EventDetectedThumbnail`,
`EventThumbnailGroup`): camelCase keys, times in epoch milliseconds,
`metadata.detectedThumbnails[]` entries with `type`, `name`, `confidence`,
`clockBestWall`, `group.matchedName` and `attributes`.

Ids, names and times are made up.

| File | What it stands for |
| --- | --- |
| `bootstrap_cameras.json` | `GET bootstrap`, trimmed to the cameras (names in mixed case on purpose) |
| `event_vehicle_plate.json` | vehicle at the gate with plate reads (the same plate on a `vehicle` and a `licensePlate` thumbnail, plus a second plate with no match) |
| `event_vehicle_no_plate.json` | vehicle at the driveway, no plate |
| `event_person.json` | person at the porch (a named `face` thumbnail that is not a plate) |
| `event_ongoing.json` | vehicle at the circle, `end: null` |
| `events_list.json` | `GET events`: the four above plus a motion event and an event on an out-of-scope camera |

**Before C1 merges**, run `protect-visits check-protect` against the UNVR. It
prints the last vehicle event's field paths. If plate text, times or the camera
id live somewhere else, fix `protect_visits/protect/plates.py` (or
`events.py`) and these fixtures to match, and paste the output into the PR.
