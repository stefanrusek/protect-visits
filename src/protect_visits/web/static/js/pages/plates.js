// Plates page (/plates, also /stats): plate-reliability statistics.

import { api, ApiError } from "../api.js";
import { h, clear, notice } from "../dom.js";
import { directionLabel, formatDay, formatShare } from "../format.js";

const PERIODS = [7, 30, 90, 365];
const DEFAULT_DAYS = 30;

function daysFrom(searchParams) {
  const n = Number.parseInt(searchParams.get("days") || "", 10);
  return Number.isInteger(n) && n >= 1 && n <= 3650 ? n : DEFAULT_DAYS;
}

function shareCell(share) {
  const bar = h("span", { class: "share-bar", "aria-hidden": "true" }, h("span"));
  if (share !== null && share !== undefined && Number.isFinite(share)) {
    bar.firstChild.style.width = `${Math.round(Math.min(1, Math.max(0, share)) * 100)}%`;
  }
  return h("td", { class: "num" }, formatShare(share), bar);
}

function table(headers, rows, label) {
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      { "aria-label": label },
      h("thead", {}, h("tr", {}, headers.map(([text, num]) => h("th", { class: num ? "num" : null, scope: "col", text })))),
      h("tbody", {}, rows),
    ),
  );
}

function tile(value, label, id) {
  return h("div", { class: "tile", id }, h("span", { class: "value", text: value }), h("span", { class: "label", text: label }));
}

function statsView(stats) {
  const visits = stats.visits || { total: 0, with_plate: 0, share: null };
  const parts = [
    h(
      "div",
      { class: "stat-tiles" },
      tile(String(visits.total), "Visits", "stat-visits"),
      tile(String(visits.with_plate), "With a plate", "stat-with-plate"),
      tile(formatShare(visits.share), "Share", "stat-share"),
    ),
  ];

  parts.push(h("h2", { text: "By camera" }));
  parts.push(h("p", { class: "muted", text: "Vehicle detections on each camera, and how many had a plate read." }));
  parts.push(
    table(
      [["Camera"], ["Vehicles", true], ["Plates", true], ["Share", true]],
      (stats.cameras || []).map((c) =>
        h(
          "tr",
          { dataset: { camera: c.key } },
          h("td", {}, h("div", { text: c.name || c.key }), h("div", { class: "variants", text: directionLabel(c.plate_direction) })),
          h("td", { class: "num", text: String(c.vehicle_detections) }),
          h("td", { class: "num", text: String(c.with_plate) }),
          shareCell(c.share),
        ),
      ),
      "Plate reads by camera",
    ),
  );

  parts.push(h("h2", { text: "Most seen plates" }));
  const top = stats.top_plates || [];
  if (top.length === 0) {
    parts.push(h("p", { class: "muted", text: "No plates were read in this period." }));
  } else {
    parts.push(
      table(
        [["Plate"], ["Visits", true], ["Reads", true], ["Last seen", true]],
        top.map((p) =>
          h(
            "tr",
            { dataset: { plate: p.plate } },
            h("td", {}, h("span", { class: "plate", text: p.plate })),
            h("td", { class: "num", text: String(p.visits) }),
            h("td", { class: "num", text: String(p.reads) }),
            h("td", { class: "num", text: formatDay(p.last_seen) }),
          ),
        ),
        "Most seen plates",
      ),
    );
  }

  parts.push(h("h2", { text: "Consistency of repeat plates" }));
  parts.push(
    h("p", {
      class: "muted",
      text: "For plates seen in two or more visits: in how many of those visits every read agreed, and how many of their reads were this plate.",
    }),
  );
  const repeat = stats.repeat_plates || [];
  if (repeat.length === 0) {
    parts.push(h("p", { class: "muted", text: "No plate was seen in more than one visit in this period." }));
  } else {
    parts.push(
      table(
        [["Plate"], ["Visits agreeing", true], ["Reads agreeing", true]],
        repeat.map((p) =>
          h(
            "tr",
            { dataset: { plate: p.plate } },
            h(
              "td",
              {},
              h("span", { class: "plate", text: p.plate }),
              (p.raw_variants || []).length > 0 &&
                h("div", { class: "variants", text: `As read: ${p.raw_variants.map((v) => `${v.raw} ×${v.count}`).join(", ")}` }),
            ),
            h("td", { class: "num" }, `${p.consistent_visits} of ${p.visits}`, h("br"), formatShare(p.visit_share)),
            h("td", { class: "num" }, `${p.same_reads} of ${p.reads}`, h("br"), formatShare(p.read_share)),
          ),
        ),
        "Consistency of repeat plates",
      ),
    );
  }
  return parts;
}

export async function render(main, ctx) {
  ctx.setTitle("Plates");
  const days = daysFrom(ctx.query);
  const select = h(
    "select",
    { id: "period", name: "days" },
    [...new Set([...PERIODS, days])].sort((a, b) => a - b).map((n) => h("option", { value: String(n), text: `Last ${n} days` })),
  );
  select.value = String(days);
  select.addEventListener("change", () => {
    const n = Number.parseInt(select.value, 10);
    ctx.navigate(n === DEFAULT_DAYS ? window.location.pathname : `${window.location.pathname}?days=${n}`, { replace: true, keepScroll: true });
  });
  const body = h("div", { id: "plate-stats" }, h("p", { class: "loading", text: "Loading plate statistics…" }));
  main.append(
    h("h1", { text: "Plate reliability" }),
    h("p", { class: "muted", text: "How often Protect reads a plate, and whether it reads the same plate the same way." }),
    h("div", { class: "period" }, h("label", { for: "period", text: "Period" }), select),
    body,
  );
  try {
    const stats = await api(`/api/stats/plates?days=${days}`);
    if (!ctx.isCurrent()) return null;
    clear(body);
    body.append(...statsView(stats));
  } catch (err) {
    if (!ctx.isCurrent()) return null;
    clear(body);
    body.append(notice(err instanceof ApiError ? err.message : "Couldn't load the plate statistics.", "error"));
  }
  return null;
}
