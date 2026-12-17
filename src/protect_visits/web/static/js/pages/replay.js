// Replay page (/replay): feed a past window's detections through the worker again
// (spec C12b), to test the pipeline without waiting for a car.
//
// The form sends wall-clock times as typed (local time in the server's
// PV_TIMEZONE); the server checks them as the CLI does and forwards them to the
// worker. Preview is a dry run. Replay then polls /api/visits for the replayed
// visits whose start lies in the window and links to them.

import { api, ApiError, query } from "../api.js";
import { h, clear, notice } from "../dom.js";
import { formatDay, formatClock, formatDuration, toLocalInput, toMs, typesLabel } from "../format.js";

/** Waiting for the result: poll every pollMs, give up after limitMs, and stop
 * settleMs after the last new visit appeared. Tests shorten these. */
export const timing = { pollMs: 5000, limitMs: 5 * 60 * 1000, settleMs: 30 * 1000, maxPages: 20 };

const STATE_NAMES = { ready: "Ready", failed: "Failed" };

function describe(err) {
  if (!(err instanceof ApiError)) return err && err.message ? err.message : String(err);
  const detail = err.detail;
  if (err.status === 409) return detail || "A visit is open right now. Try again in a minute.";
  if (err.status === 400 && detail) return detail;
  if (err.status === 502 && detail) {
    return /^worker unreachable/i.test(detail) ? detail : `The replay failed: ${detail}`;
  }
  return err.message;
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

export async function render(main, ctx) {
  ctx.setTitle("Replay");
  const body = h("div", { id: "replay-body" }, h("p", { class: "loading", text: "Loading…" }));
  main.append(h("h1", { text: "Replay a past visit" }), body);

  let info;
  try {
    info = await api("/api/replay");
  } catch (err) {
    if (!ctx.isCurrent()) return null;
    clear(body);
    body.append(notice(err instanceof ApiError ? err.message : "Couldn't load the replay form.", "error"));
    return null;
  }
  if (!ctx.isCurrent()) return null;

  const timeZone = info.timezone;
  const opts = { timeZone };
  const cameraNames = new Map((info.cameras || []).map((c) => [c.key, c.name || c.key]));
  const now = Date.now();
  const fromInput = h("input", { type: "datetime-local", id: "replay-from", name: "from", required: true });
  const toInput = h("input", { type: "datetime-local", id: "replay-to", name: "to", required: true });
  fromInput.value = toLocalInput(now - 60 * 60 * 1000, timeZone);
  toInput.value = toLocalInput(now, timeZone);
  const boxes = (info.cameras || []).map((c) => {
    const box = h("input", { type: "checkbox", name: "camera", value: c.key, id: `replay-camera-${c.key}` });
    box.checked = true;
    return { key: c.key, box, label: h("label", { class: "check", for: `replay-camera-${c.key}` }, box, h("span", { text: c.name || c.key })) };
  });
  const preview = h("button", { type: "button", class: "btn", id: "replay-preview", text: "Preview" });
  const run = h("button", { type: "button", class: "btn btn-primary", id: "replay-run", text: "Replay" });
  const result = h("div", { id: "replay-result", "aria-live": "polite" });

  clear(body);
  body.append(
    h(
      "p",
      { class: "muted" },
      "Feed the detections Protect recorded in a past window through the pipeline again, to test it without waiting for a car. ",
      `Times are local time (${timeZone}); the window is at most ${info.max_hours} hours. The visit is marked Replay.`,
    ),
    h(
      "section",
      { class: "panel replay-form" },
      h(
        "div",
        { class: "fields" },
        h("label", { class: "field", for: "replay-from" }, h("span", { text: "From" }), fromInput),
        h("label", { class: "field", for: "replay-to" }, h("span", { text: "To" }), toInput),
      ),
      h("fieldset", { class: "cameras", id: "replay-cameras" }, h("legend", { text: "Cameras" }), boxes.map((b) => b.label)),
      h("div", { class: "btn-row" }, preview, run),
    ),
    result,
  );

  let busy = false;
  let generation = 0; // bumped by every new request and on leaving the page
  let timer = 0;
  let controller = null;

  function stopWaiting() {
    generation += 1;
    clearTimeout(timer);
    if (controller) controller.abort();
    controller = null;
  }

  function setBusy(value) {
    busy = value;
    preview.disabled = value;
    run.disabled = value;
  }

  function cameraName(key) {
    return cameraNames.get(key) || key;
  }

  function when(iso) {
    const day = formatDay(iso, opts);
    return day ? `${day}, ${formatClock(iso, { ...opts, seconds: true })}` : "";
  }

  function detectionList(detections) {
    return h(
      "ul",
      { class: "replay-detections", id: "replay-detections" },
      detections.map((d) =>
        h(
          "li",
          { dataset: { eventId: d.event_id || "" } },
          h("span", { class: "when", text: when(d.start) }),
          h("span", { class: "chip", text: cameraName(d.camera_key) }),
          h("span", { class: "meta", text: typesLabel(d.types) }),
        ),
      ),
    );
  }

  function showAnswer(answer, dryRun) {
    const detections = Array.isArray(answer.detections) ? answer.detections : [];
    const skipped = Number(answer.skipped) || 0;
    const known = `${plural(skipped, "detection")} in this window ${skipped === 1 ? "is" : "are"} already known`;
    const parts = [h("h2", { text: dryRun ? "Preview" : "Replay" })];
    if (answer.window) {
      parts.push(h("p", { class: "muted", id: "replay-window", text: `Window: ${when(answer.window.from)} to ${when(answer.window.to)}` }));
    }
    let summary;
    if (detections.length === 0) {
      summary = dryRun
        ? `Nothing new to feed: ${known}.`
        : `Nothing new was fed (${known}), so no new visit will be made.`;
    } else if (dryRun) {
      summary = `Replay would feed ${plural(detections.length, "detection")} (${known}). Nothing was fed.`;
    } else {
      summary = `Fed ${plural(Number(answer.fed) || detections.length, "detection")} (${known}).`;
    }
    parts.push(h("p", { id: "replay-summary", text: summary }));
    if (detections.length) parts.push(detectionList(detections));
    clear(result);
    result.append(h("section", { class: "panel" }, parts));
    return result.firstChild;
  }

  async function findVisits(from, to, signal) {
    const found = [];
    let before = "";
    for (let page = 0; page < timing.maxPages; page += 1) {
      const data = await api(`/api/visits${query({ limit: 30, before })}`, { signal });
      const visits = Array.isArray(data.visits) ? data.visits : [];
      for (const v of visits) {
        const start = toMs(v.start);
        if (v.replayed && start !== null && start >= from && start <= to) found.push(v);
      }
      const last = visits.length ? toMs(visits[visits.length - 1].start) : null;
      if (!data.next_before || (last !== null && last < from)) break;
      before = data.next_before;
    }
    return found;
  }

  function visitItem(v) {
    const state = STATE_NAMES[v.state] || v.state;
    const names = (v.cameras || []).map((c) => c.name || c.key).join(", ");
    return h(
      "li",
      { dataset: { visitId: v.id } },
      h("a", { href: `/visits/${v.id}`, text: `Visit ${when(v.start)} · ${formatDuration(v.duration_seconds, v.capped)}` }),
      h("span", { class: ["badge", v.state === "failed" ? "badge-failed" : "badge-ok"], text: state }),
      names && h("span", { class: "meta", text: names }),
    );
  }

  function waitForVisits(panel, answer) {
    const from = toMs(answer.window && answer.window.from);
    const to = toMs(answer.window && answer.window.to);
    if (from === null || to === null) return;
    const mine = generation;
    const status = h("p", { class: "status-line", id: "replay-wait", role: "status", text: "Waiting for the replayed visit to be exported and rendered…" });
    const list = h("ul", { class: "replay-visits", id: "replay-visits" });
    const problem = h("div");
    panel.append(h("h3", { text: "Replayed visits" }), status, list, problem);
    const started = Date.now();
    let lastNew = 0;
    const shown = new Set();

    async function poll() {
      if (mine !== generation) return;
      controller = new AbortController();
      try {
        const visits = await findVisits(from, to, controller.signal);
        if (mine !== generation) return;
        clear(problem);
        for (const v of visits) {
          if (shown.has(v.id)) continue;
          shown.add(v.id);
          lastNew = Date.now();
          list.append(visitItem(v));
        }
      } catch (err) {
        if (mine !== generation || (err && err.name === "AbortError")) return;
        clear(problem);
        problem.append(notice(`Couldn't check for the visit: ${describe(err)} Still trying.`, "warn"));
      }
      const elapsed = Date.now() - started;
      if (shown.size > 0 && Date.now() - lastNew >= timing.settleMs) {
        status.className = "status-line status-on";
        status.textContent = shown.size === 1 ? "The replayed visit is ready." : "The replayed visits are ready.";
        return;
      }
      if (elapsed >= timing.limitMs) {
        if (shown.size > 0) {
          status.className = "status-line status-on";
          status.textContent = "Stopped waiting. Any later visit from this window will be in the Visits list.";
        } else {
          status.className = "status-line status-blocked";
          status.textContent =
            "No replayed visit appeared within 5 minutes. The detections may not have made a visit (for example a person alone at a camera that doesn't start visits), or it is still being exported. Check the Visits list later.";
        }
        return;
      }
      if (shown.size > 0) status.textContent = "Checking for more visits from this window…";
      timer = setTimeout(poll, timing.pollMs);
    }
    poll();
  }

  async function send(dryRun) {
    if (busy) return;
    stopWaiting();
    clear(result);
    if (!fromInput.value || !toInput.value) {
      result.append(notice("Pick both From and To.", "error"));
      return;
    }
    const chosen = boxes.filter((b) => b.box.checked).map((b) => b.key);
    if (chosen.length === 0) {
      result.append(notice("Pick at least one camera.", "error"));
      return;
    }
    const cameras = chosen.length === boxes.length ? null : chosen;
    setBusy(true);
    result.append(h("p", { class: "loading", text: dryRun ? "Checking the window…" : "Starting the replay…" }));
    const mine = generation;
    try {
      const answer = await api("/api/replay", {
        method: "POST",
        body: { from: fromInput.value, to: toInput.value, cameras, dry_run: dryRun },
      });
      if (!ctx.isCurrent() || mine !== generation) return;
      const panel = showAnswer(answer, dryRun);
      const fed = Array.isArray(answer.detections) ? answer.detections.length : 0;
      if (!dryRun && fed > 0) waitForVisits(panel, answer);
    } catch (err) {
      if (!ctx.isCurrent() || mine !== generation) return;
      clear(result);
      result.append(notice(describe(err), "error"));
    } finally {
      if (ctx.isCurrent()) setBusy(false);
    }
  }

  preview.addEventListener("click", () => send(true));
  run.addEventListener("click", () => send(false));

  return stopWaiting;
}
