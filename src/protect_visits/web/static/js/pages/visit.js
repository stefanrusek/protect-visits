// Visit page (/visits/<id>): video with a Grid / Sequence toggle, the detection
// timeline, the plate reads, details, and Delete.

import { api, ApiError } from "../api.js";
import { h, clear, notice, toast } from "../dom.js";
import {
  directionLabel,
  formatClock,
  formatConfidence,
  formatDuration,
  formatFull,
  formatWhen,
} from "../format.js";
import { renderTimeline, videoOffset, wallTime } from "../timeline.js";
import { forgetVisit } from "./visits.js";

export const MODE_KEY = "pv.videoMode";
const MODES = ["grid", "sequence"];
const MODE_NAMES = { grid: "Grid", sequence: "Sequence" };
const BUSY = new Set(["open", "closed", "exporting", "rendering"]);

function storedMode() {
  try {
    const value = window.localStorage.getItem(MODE_KEY);
    return MODES.includes(value) ? value : "grid";
  } catch {
    return "grid";
  }
}

function storeMode(mode) {
  try {
    window.localStorage.setItem(MODE_KEY, mode);
  } catch {
    // Storage can be unavailable (private mode, quota); the toggle still works.
  }
}

/** Did we arrive here from the visits list (so "back" can restore it)? */
function cameFromList() {
  const from = window.history.state && window.history.state.from;
  return typeof from === "string" && (from === "/" || from.startsWith("/?"));
}

function goBackToList(ctx) {
  if (cameFromList()) window.history.back();
  else ctx.navigate("/", { replace: true });
}

function backLink(ctx) {
  return h("a", {
    class: "back",
    href: "/",
    text: "← All visits",
    on: {
      click: (event) => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        goBackToList(ctx);
      },
    },
  });
}

function playerSection(detail) {
  const outputs = detail.outputs || {};
  const available = { grid: Boolean(outputs.grid), sequence: Boolean(outputs.sequence) };
  const preferred = storedMode();
  let mode = available[preferred] ? preferred : MODES.find((m) => available[m]) || null;

  if (!mode) {
    const parts = [notice("There is no video for this visit.", detail.state === "failed" ? "error" : "warn")];
    if (outputs.poster) parts.push(h("img", { class: "poster", src: outputs.poster, alt: "Snapshot of the visit", width: 640, height: 360 }));
    return { element: h("section", { class: "player-section" }, parts), seek() {}, onTime() {} };
  }

  const video = h("video", {
    class: "player",
    id: "player",
    controls: true,
    playsinline: true,
    preload: "metadata",
    poster: outputs.poster || null,
  });
  video.playsInline = true;

  const buttons = {};
  for (const m of MODES) {
    buttons[m] = h("button", {
      type: "button",
      dataset: { mode: m },
      "aria-pressed": "false",
      disabled: !available[m],
      title: available[m] ? null : `No ${MODE_NAMES[m].toLowerCase()} video`,
      text: MODE_NAMES[m],
      on: { click: () => setMode(m, true) },
    });
  }
  const toggle = h("div", { class: "toggle", role: "group", "aria-label": "Video layout" }, MODES.map((m) => buttons[m]));
  let timeListener = null;

  function setMode(next, fromUser) {
    if (!available[next]) return;
    if (fromUser) storeMode(next);
    if (next === mode && video.getAttribute("src")) return;
    const hadSource = Boolean(video.getAttribute("src"));
    const wall = hadSource && video.currentTime > 0 ? wallTime(mode, video.currentTime, detail) : null;
    const wasPlaying = hadSource && !video.paused && !video.ended;
    mode = next;
    for (const m of MODES) buttons[m].setAttribute("aria-pressed", String(m === mode));
    video.src = outputs[mode];
    if (wall !== null || wasPlaying) {
      video.addEventListener(
        "loadedmetadata",
        () => {
          const offset = videoOffset(mode, wall, detail);
          if (offset !== null) video.currentTime = clampTime(offset);
          if (wasPlaying) video.play().catch(() => {});
        },
        { once: true },
      );
    }
  }

  function clampTime(seconds) {
    const max = Number.isFinite(video.duration) ? Math.max(0, video.duration - 0.05) : seconds;
    return Math.min(Math.max(0, seconds), max);
  }

  function seek(wallMs) {
    const offset = videoOffset(mode, wallMs, detail);
    if (offset === null) return;
    const apply = () => {
      video.currentTime = clampTime(offset);
    };
    if (video.readyState >= 1) apply();
    else video.addEventListener("loadedmetadata", apply, { once: true });
    video.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  const errorBox = notice("The video could not be loaded. Check your connection, or reload the page to sign in again.", "error");
  errorBox.hidden = true;
  video.addEventListener("timeupdate", () => {
    if (timeListener) timeListener(wallTime(mode, video.currentTime, detail));
  });
  video.addEventListener("error", () => {
    if (video.getAttribute("src")) errorBox.hidden = false;
  });
  video.addEventListener("loadeddata", () => {
    errorBox.hidden = true;
  });

  setMode(mode, false);
  const element = h("section", { class: "player-section" }, toggle, video, errorBox);
  return {
    element,
    seek,
    onTime(listener) {
      timeListener = listener;
    },
  };
}

function plateList(detail) {
  const reads = [...(detail.plate_reads || [])].sort((a, b) => String(a.at || "").localeCompare(String(b.at || "")));
  if (reads.length === 0) return h("p", { class: "muted", text: "No plates were read during this visit." });
  return h(
    "ul",
    { class: "plate-reads" },
    reads.map((read) => {
      const meta = [
        read.camera_name || read.camera_key,
        directionLabel(read.direction_hint),
        read.at ? formatClock(read.at, { seconds: true }) : "time unknown",
        `confidence ${formatConfidence(read.confidence)}`,
      ].join(" · ");
      return h(
        "li",
        { class: "plate-read", dataset: { plate: read.plate } },
        h("span", { class: "plate", text: read.plate }),
        read.raw && read.raw !== read.plate && h("span", { class: "meta", text: `read as “${read.raw}”` }),
        read.matched_name && h("span", { class: "chip", text: read.matched_name }),
        h("span", { class: "meta", text: meta }),
      );
    }),
  );
}

function detailsSection(detail) {
  const rows = [
    ["Started", formatFull(detail.start)],
    ["Ended", formatFull(detail.end)],
    ["Length", formatDuration(detail.duration_seconds, detail.capped)],
    ["State", detail.state],
  ];
  for (const cam of detail.cameras || []) {
    let text = cam.has_clip ? "footage exported" : "no footage";
    if (cam.error) text = `no footage (${cam.error})`;
    rows.push([cam.name || cam.key, text]);
  }
  if (detail.rendered_at) rows.push(["Rendered", formatFull(detail.rendered_at)]);
  if (detail.app_version) rows.push(["App version", detail.app_version]);
  rows.push(["Visit id", detail.id]);
  return h(
    "details",
    { class: "panel" },
    h("summary", { text: "Details" }),
    h("dl", { class: "details-grid" }, rows.map(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })])),
  );
}

function deleteSection(detail, ctx) {
  const message = h("p", { class: "notice", role: "status", hidden: true });
  const cancel = h("button", { type: "button", class: "btn", text: "Cancel" });
  const confirm = h("button", { type: "button", class: "btn btn-danger btn-solid", id: "confirm-delete", text: "Delete" });
  const dialog = h(
    "dialog",
    { id: "delete-dialog", "aria-labelledby": "delete-title" },
    h("h2", { id: "delete-title", text: "Delete this visit?" }),
    h("p", { text: "Its videos, snapshot and record are removed for good. This can't be undone." }),
    message,
    h("div", { class: "btn-row" }, cancel, confirm),
  );

  function say(text, kind) {
    message.textContent = text;
    message.className = `notice${kind ? ` notice-${kind}` : ""}`;
    message.hidden = !text;
  }

  async function doDelete() {
    confirm.disabled = true;
    cancel.disabled = true;
    say("Deleting…", "");
    try {
      await api(`/api/visits/${encodeURIComponent(detail.id)}`, { method: "DELETE" });
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 404)) {
        confirm.disabled = false;
        cancel.disabled = false;
        if (err instanceof ApiError && err.status === 409) {
          say("This visit is still being processed, so it can't be deleted yet. Please try again once it's finished.", "warn");
        } else {
          say(err instanceof ApiError ? err.message : "Couldn't delete the visit. Please try again.", "error");
        }
        return;
      }
      // 404: it is already gone, which is what we wanted.
    }
    forgetVisit(detail.id);
    if (dialog.open) dialog.close();
    toast("Visit deleted.");
    goBackToList(ctx);
  }

  cancel.addEventListener("click", () => dialog.close());
  confirm.addEventListener("click", () => doDelete());
  dialog.addEventListener("close", () => say("", ""));

  const open = h("button", {
    type: "button",
    class: "btn btn-danger",
    id: "delete-visit",
    text: "Delete visit",
    on: {
      click: () => {
        say("", "");
        confirm.disabled = false;
        cancel.disabled = false;
        if (typeof dialog.showModal === "function") dialog.showModal();
        else if (window.confirm("Delete this visit? This can't be undone.")) doDelete();
      },
    },
  });
  return h("section", { class: "btn-row" }, open, dialog);
}

export async function render(main, ctx) {
  const id = ctx.params.id;
  ctx.setTitle("Visit");
  main.append(backLink(ctx), h("p", { class: "loading", text: "Loading the visit…" }));
  let detail;
  try {
    detail = await api(`/api/visits/${encodeURIComponent(id)}`);
  } catch (err) {
    if (!ctx.isCurrent()) return null;
    clear(main);
    main.append(backLink(ctx));
    if (err instanceof ApiError && err.status === 404) {
      main.append(h("h1", { text: "Visit not found" }), notice("This visit doesn't exist. It may have been deleted.", ""));
    } else {
      main.append(
        notice(
          err instanceof ApiError ? err.message : "Couldn't load this visit.",
          "error",
          " ",
          h("button", {
            type: "button",
            class: "btn",
            text: "Try again",
            on: { click: () => ctx.navigate(window.location.pathname, { replace: true, keepScroll: true }) },
          }),
        ),
      );
    }
    return null;
  }
  if (!ctx.isCurrent()) return null;
  clear(main);
  ctx.setTitle(`Visit ${formatWhen(detail.start)}`);

  const head = h(
    "div",
    { class: "visit-head" },
    h("h1", { text: formatWhen(detail.start) || "Visit" }),
    h("span", { class: "muted", text: formatDuration(detail.duration_seconds, detail.capped) }),
    detail.state !== "ready" && h("span", { class: "badge badge-failed", text: detail.state === "failed" ? "Failed" : detail.state }),
    detail.replayed && h("span", { class: "badge badge-replay", text: "Replay", title: "Fed by protect-visits replay" }),
  );
  const cameraChips = h(
    "ul",
    { class: "chips", "aria-label": "Cameras" },
    (detail.cameras || []).map((c) => h("li", { class: "chip", text: c.name || c.key })),
  );
  main.append(backLink(ctx), head, cameraChips);

  if (detail.state === "failed") {
    main.append(notice(`This visit could not be finished: ${detail.error || "unknown error"}`, "error"));
  } else if (BUSY.has(detail.state)) {
    main.append(
      notice(
        `This visit is still being processed (${detail.state}). Its videos appear once it's ready.`,
        "warn",
        " ",
        h("button", {
          type: "button",
          class: "btn",
          text: "Refresh",
          on: { click: () => ctx.navigate(window.location.pathname, { replace: true, keepScroll: true }) },
        }),
      ),
    );
  }

  const player = playerSection(detail);
  const timeline = renderTimeline(detail, (wallMs) => player.seek(wallMs));
  player.onTime((wallMs) => timeline.setPlayhead(wallMs));
  const plateCount = (detail.plate_reads || []).length;

  main.append(
    player.element,
    h("section", { class: "panel", id: "timeline" }, h("h2", { text: "Timeline" }), timeline.element),
    h("section", { class: "panel", id: "plates" }, h("h2", { text: plateCount ? `Plates (${plateCount})` : "Plates" }), plateList(detail)),
    detailsSection(detail),
    deleteSection(detail, ctx),
  );

  return () => {
    const video = main.querySelector("video");
    if (video) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
  };
}
