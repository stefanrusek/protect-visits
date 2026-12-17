// The detection timeline of a visit: one row per camera, a bar per detection and
// a marker per plate read, laid out in percentages of the visit's time range.
// layoutTimeline() and the video time mappings are pure (checked under Node);
// renderTimeline() builds the DOM and places pieces through the CSSOM.

import { h } from "./dom.js";
import { formatClock, typesLabel, directionLabel, toMs } from "./format.js";

const ms = toMs;

/** The time range shown: the render window when known, else the detections' span. */
export function timeRange(detail) {
  const w = detail.window;
  if (w && ms(w.start) !== null && ms(w.end) !== null && ms(w.end) > ms(w.start)) {
    return { start: ms(w.start), end: ms(w.end) };
  }
  const starts = [];
  const ends = [];
  for (const d of detail.detections || []) {
    const s = ms(d.start);
    if (s === null) continue;
    starts.push(s);
    const e = ms(d.end);
    if (e !== null) ends.push(e);
  }
  for (const p of detail.plate_reads || []) {
    const a = ms(p.at);
    if (a !== null) ends.push(a);
  }
  const visitStart = ms(detail.start);
  const visitEnd = ms(detail.end) ?? ms(detail.closed_at);
  if (visitStart !== null) starts.push(visitStart);
  if (visitEnd !== null) ends.push(visitEnd);
  if (starts.length === 0) return null;
  const start = Math.min(...starts);
  const end = Math.max(start + 1000, ...ends, ...starts);
  return { start, end };
}

/** Rows of bars and markers with left/width in percent of the range. */
export function layoutTimeline(detail) {
  const range = timeRange(detail);
  if (!range) return null;
  const span = Math.max(range.end - range.start, 1000);
  const pct = (t) => Math.min(100, Math.max(0, ((t - range.start) / span) * 100));

  const rows = [];
  const byKey = new Map();
  const rowFor = (key, name) => {
    if (!byKey.has(key)) {
      const row = { key, name: name || key, bars: [], markers: [] };
      byKey.set(key, row);
      rows.push(row);
    }
    return byKey.get(key);
  };
  for (const cam of detail.cameras || []) rowFor(cam.key, cam.name);

  const detectionStart = new Map();
  for (const d of detail.detections || []) {
    const s = ms(d.start);
    if (s === null) continue;
    detectionStart.set(d.event_id, s);
    const e = ms(d.end);
    const open = e === null;
    const end = open ? range.end : Math.max(e, s);
    const types = Array.isArray(d.types) ? d.types : [];
    const left = pct(s);
    rowFor(d.camera_key, d.camera_name).bars.push({
      eventId: d.event_id,
      startMs: s,
      endMs: open ? null : e,
      left,
      width: Math.max(0, pct(end) - left),
      open,
      person: types.includes("person") && !types.includes("vehicle") && !types.includes("licensePlate"),
      types,
    });
  }
  for (const p of detail.plate_reads || []) {
    const at = ms(p.at) ?? detectionStart.get(p.event_id) ?? null;
    if (at === null) continue;
    rowFor(p.camera_key, p.camera_name).markers.push({
      plate: p.plate,
      atMs: at,
      exact: ms(p.at) !== null,
      left: pct(at),
      direction: p.direction_hint,
    });
  }
  return { start: range.start, end: range.end, rows };
}

function planShots(detail) {
  const shots = [];
  let offset = 0;
  for (const entry of detail.sequence_plan || []) {
    const s = ms(entry.start);
    const e = ms(entry.end);
    if (s === null || e === null || e <= s) continue;
    shots.push({ start: s, end: e, offset });
    offset += (e - s) / 1000;
  }
  return shots;
}

/** Seconds into the given video ("grid" or "sequence") for a wall time, or null. */
export function videoOffset(mode, wallMs, detail) {
  if (wallMs === null || wallMs === undefined) return null;
  if (mode === "sequence") {
    const shots = planShots(detail);
    if (shots.length === 0) return null;
    for (const shot of shots) {
      if (wallMs < shot.start) return shot.offset; // before it or in a gap: its first frame
      if (wallMs < shot.end) return shot.offset + (wallMs - shot.start) / 1000;
    }
    const last = shots[shots.length - 1];
    return last.offset + (last.end - last.start) / 1000;
  }
  const w = detail.window;
  const start = w ? ms(w.start) : null;
  if (start === null) return null;
  return Math.max(0, (wallMs - start) / 1000);
}

/** The wall time (ms) shown at `seconds` into the given video, or null. */
export function wallTime(mode, seconds, detail) {
  if (!Number.isFinite(seconds)) return null;
  if (mode === "sequence") {
    const shots = planShots(detail);
    if (shots.length === 0) return null;
    for (const shot of shots) {
      const length = (shot.end - shot.start) / 1000;
      if (seconds < shot.offset + length) return shot.start + Math.max(0, seconds - shot.offset) * 1000;
    }
    return shots[shots.length - 1].end;
  }
  const w = detail.window;
  const start = w ? ms(w.start) : null;
  return start === null ? null : start + seconds * 1000;
}

/**
 * Build the timeline. onSeek(wallMs) is called when a bar or marker is chosen.
 * Returns { element, setPlayhead(wallMs | null) }.
 */
export function renderTimeline(detail, onSeek) {
  const layout = layoutTimeline(detail);
  if (!layout || layout.rows.length === 0) {
    return { element: h("p", { class: "muted", text: "No detections recorded." }), setPlayhead() {} };
  }
  const span = Math.max(layout.end - layout.start, 1000);
  const playheads = [];
  const rows = layout.rows.map((row) => {
    const track = h("div", { class: "tl-track" });
    for (const bar of row.bars) {
      const when = `${formatClock(new Date(bar.startMs).toISOString(), { seconds: true })} to ${
        bar.open ? "end (still open)" : formatClock(new Date(bar.endMs).toISOString(), { seconds: true })
      }`;
      const label = `${row.name}: ${typesLabel(bar.types)}, ${when}`;
      const el = h("button", {
        type: "button",
        class: ["tl-bar", bar.person && "tl-person", bar.open && "tl-open"],
        title: label,
        "aria-label": label,
        on: { click: () => onSeek && onSeek(bar.startMs) },
      });
      el.style.left = `${bar.left}%`;
      el.style.width = `${bar.width}%`;
      track.append(el);
    }
    for (const marker of row.markers) {
      const label = `Plate ${marker.plate} at ${formatClock(new Date(marker.atMs).toISOString(), {
        seconds: true,
      })}${marker.exact ? "" : " (time of its detection)"}, ${directionLabel(marker.direction)}`;
      const el = h("button", {
        type: "button",
        class: "tl-marker",
        title: label,
        "aria-label": label,
        on: { click: () => onSeek && onSeek(marker.atMs) },
      });
      el.style.left = `${marker.left}%`;
      track.append(el);
    }
    const playhead = h("div", { class: "tl-playhead", hidden: true, "aria-hidden": "true" });
    playheads.push(playhead);
    track.append(playhead);
    return h("div", { class: "tl-row", dataset: { camera: row.key } },
      h("span", { class: "tl-label", title: row.name, text: row.name }),
      track,
    );
  });
  const axis = h("div", { class: "tl-axis", "aria-hidden": "true" },
    h("span", { text: formatClock(new Date(layout.start).toISOString(), { seconds: true }) }),
    h("span", { text: formatClock(new Date(layout.end).toISOString(), { seconds: true }) }),
  );
  const legend = h("div", { class: "tl-legend" },
    h("span", {}, h("span", { class: "swatch" }), "Vehicle"),
    h("span", {}, h("span", { class: "swatch swatch-person" }), "Person"),
    h("span", {}, h("span", { class: "swatch swatch-plate" }), "Plate read"),
  );
  const element = h("div", { class: "timeline", role: "group", "aria-label": "Detection timeline" }, rows, axis, legend);
  function setPlayhead(wallMs) {
    const show = wallMs !== null && wallMs !== undefined && wallMs >= layout.start && wallMs <= layout.end;
    for (const ph of playheads) {
      ph.hidden = !show;
      if (show) ph.style.left = `${((wallMs - layout.start) / span) * 100}%`;
    }
  }
  return { element, setPlayhead };
}
