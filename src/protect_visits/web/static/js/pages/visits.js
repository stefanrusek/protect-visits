// Visits page (/): newest-first cards with infinite scroll and camera / plate filters.

import { api, query, ApiError } from "../api.js";
import { h, clear, notice } from "../dom.js";
import { formatDuration, formatWhen } from "../format.js";

export const PAGE_SIZE = 30;
const CACHE_MS = 5 * 60 * 1000;
const PRELOAD_PX = 800;

// The last list shown, so that "back" from a visit returns to the same place.
let cache = null;

/** Drop a deleted visit from the remembered list. */
export function forgetVisit(id) {
  if (cache) cache.items = cache.items.filter((v) => v.id !== id);
}

function filtersFrom(searchParams) {
  const camera = searchParams.get("camera") || "";
  const raw = searchParams.get("has_plate");
  const hasPlate = raw === "true" || raw === "false" ? raw : "";
  return { camera, hasPlate };
}

function filterQuery(filters) {
  return query({ camera: filters.camera, has_plate: filters.hasPlate });
}

function card(visit) {
  const when = formatWhen(visit.start);
  const poster = visit.poster_url
    ? h("img", {
        class: "poster",
        src: visit.poster_url,
        alt: "",
        width: 640,
        height: 360,
        loading: "lazy",
        decoding: "async",
      })
    : h("div", { class: "poster poster-missing", text: visit.state === "failed" ? "No video" : "No preview" });
  const cameras = (visit.cameras || []).map((c) => h("li", { class: "chip", text: c.name || c.key }));
  const plates = (visit.plates || []).map((p) => h("li", { class: "plate", text: p }));
  const failed = visit.state !== "ready";
  return h(
    "li",
    { dataset: { visitId: visit.id } },
    h(
      "a",
      { class: "card", href: `/visits/${visit.id}` },
      poster,
      h(
        "div",
        { class: "card-body" },
        h(
          "div",
          { class: "card-head" },
          h("span", { class: "card-when", text: when }),
          h("span", { class: "card-duration", text: formatDuration(visit.duration_seconds, visit.capped) }),
        ),
        (failed || visit.replayed) &&
          h(
            "div",
            { class: "badges" },
            failed && h("span", { class: "badge badge-failed", text: visit.state === "failed" ? "Failed" : visit.state }),
            visit.replayed && h("span", { class: "badge badge-replay", text: "Replay", title: "Fed by protect-visits replay" }),
          ),
        failed && visit.error && h("p", { class: "card-error", text: visit.error }),
        cameras.length > 0 && h("ul", { class: "chips", "aria-label": "Cameras" }, cameras),
        plates.length > 0 && h("ul", { class: "chips", "aria-label": "Plates" }, plates),
      ),
    ),
  );
}

export async function render(main, ctx) {
  ctx.setTitle("");
  const filters = filtersFrom(ctx.query);
  const key = filterQuery(filters);
  const restore = ctx.popped && cache && cache.key === key && Date.now() - cache.at < CACHE_MS;
  const state = restore
    ? { ...cache, loading: false }
    : { key, items: [], next: undefined, cameras: new Map(), configured: [], loading: false, at: Date.now(), scrollY: 0 };
  cache = state;
  let alive = true;

  const cameraSelect = h("select", { name: "camera" }, h("option", { value: "", text: "All cameras" }));
  const plateSelect = h(
    "select",
    { name: "has_plate" },
    h("option", { value: "", text: "Any" }),
    h("option", { value: "true", text: "With a plate" }),
    h("option", { value: "false", text: "Without a plate" }),
  );
  plateSelect.value = filters.hasPlate;
  const list = h("ul", { class: "cards", id: "visit-list" });
  const status = h("div", { class: "list-status" });
  const moreButton = h("button", { type: "button", class: "btn", id: "load-more", hidden: true, text: "Load more" });
  const sentinel = h("div", { class: "sentinel", "aria-hidden": "true" });

  main.append(
    h("h1", { text: "Visits" }),
    h(
      "div",
      { class: "filters", role: "search" },
      h("label", {}, "Camera", cameraSelect),
      h("label", {}, "Plate", plateSelect),
    ),
    list,
    status,
    h("div", { class: "btn-row" }, moreButton),
    sentinel,
  );

  // Camera names by key; configured cameras keep their configured order.
  function addCameras(cams, configured = false) {
    for (const c of cams) {
      if (!c || !c.key) continue;
      const known = state.cameras.get(c.key);
      if (configured || known === undefined || known === c.key) state.cameras.set(c.key, c.name || c.key);
    }
    if (configured) state.configured = cams.filter((c) => c && c.key).map((c) => c.key);
    if (filters.camera && !state.cameras.has(filters.camera)) state.cameras.set(filters.camera, filters.camera);
    const order = [
      ...state.configured.filter((k) => state.cameras.has(k)),
      ...[...state.cameras.keys()].filter((k) => !state.configured.includes(k)).sort(),
    ];
    const current = [...cameraSelect.options].map((o) => `${o.value}=${o.textContent}`).join("|");
    const wanted = ["=All cameras", ...order.map((k) => `${k}=${state.cameras.get(k)}`)].join("|");
    if (current === wanted) return;
    clear(cameraSelect);
    cameraSelect.append(h("option", { value: "", text: "All cameras" }));
    for (const k of order) cameraSelect.append(h("option", { value: k, text: state.cameras.get(k) }));
    cameraSelect.value = filters.camera;
  }

  function onFilterChange() {
    const next = { camera: cameraSelect.value, hasPlate: plateSelect.value };
    ctx.navigate(`/${filterQuery(next)}`, { replace: true });
  }
  cameraSelect.addEventListener("change", onFilterChange);
  plateSelect.addEventListener("change", onFilterChange);

  function showStatus() {
    clear(status);
    moreButton.hidden = !(state.next && !state.error);
    if (state.error) {
      status.append(
        notice(
          state.error,
          "error",
          " ",
          h("button", { type: "button", class: "btn", text: "Try again", on: { click: () => loadMore() } }),
        ),
      );
    } else if (state.loading) {
      status.append(h("p", { class: "list-end", text: "Loading…" }));
    } else if (state.next === null && state.items.length === 0) {
      const filtered = filters.camera || filters.hasPlate;
      status.append(
        h("p", { class: "list-end", text: filtered ? "No visits match these filters." : "No visits yet." }),
      );
    } else if (state.next === null) {
      status.append(h("p", { class: "list-end", text: "That's all the visits." }));
    }
  }

  function nearBottom() {
    return sentinel.getBoundingClientRect().top < window.innerHeight + PRELOAD_PX;
  }

  async function loadMore() {
    if (!alive || state.loading || state.next === null) return;
    state.loading = true;
    state.error = null;
    showStatus();
    try {
      const data = await api(
        `/api/visits${query({
          limit: PAGE_SIZE,
          before: state.next || "",
          camera: filters.camera,
          has_plate: filters.hasPlate,
        })}`,
      );
      if (!alive) return;
      const known = new Set(state.items.map((v) => v.id));
      const fresh = (data.visits || []).filter((v) => !known.has(v.id));
      state.items.push(...fresh);
      state.next = data.next_before || null;
      list.append(...fresh.map(card));
      addCameras(fresh.flatMap((v) => v.cameras || []));
    } catch (err) {
      if (!alive) return;
      state.error = err instanceof ApiError ? err.message : "Couldn't load visits. Please try again.";
    } finally {
      state.loading = false;
    }
    if (!alive) return;
    showStatus();
    if (state.next && !state.error && nearBottom()) loadMore();
  }
  moreButton.addEventListener("click", () => loadMore());

  // The camera list: configured cameras from the stats endpoint (which lists every
  // configured camera in order), plus any camera seen in the visits themselves.
  addCameras([]);
  api("/api/stats/plates?days=1")
    .then((stats) => {
      if (alive) addCameras(stats.cameras || [], true);
    })
    .catch(() => {});

  const observer =
    "IntersectionObserver" in window
      ? new IntersectionObserver(
          (entries) => {
            if (entries.some((e) => e.isIntersecting)) loadMore();
          },
          { rootMargin: `0px 0px ${PRELOAD_PX}px 0px` },
        )
      : null;

  if (restore) {
    list.append(...state.items.map(card));
    addCameras(state.items.flatMap((v) => v.cameras || []));
    showStatus();
    window.scrollTo(0, state.scrollY || 0);
  } else {
    await loadMore();
  }
  if (observer) observer.observe(sentinel);

  return () => {
    alive = false;
    state.scrollY = window.scrollY;
    state.at = Date.now();
    if (observer) observer.disconnect();
  };
}
