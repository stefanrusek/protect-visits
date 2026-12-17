// Entry point: a small client-side router over the pages, and the service
// worker registration. Pages export render(main, context) and may return a cleanup
// function, called before the next page renders.

import { clear, h, notice } from "./dom.js";
import { isVisitId } from "./format.js";
import * as visitsPage from "./pages/visits.js";
import * as visitPage from "./pages/visit.js";
import * as platesPage from "./pages/plates.js";
import * as replayPage from "./pages/replay.js";
import * as settingsPage from "./pages/settings.js";

const TITLE = "Protect Visits";

function match(pathname) {
  if (pathname === "/" || pathname === "/index.html") return { page: visitsPage, nav: "visits", params: {} };
  const visit = /^\/visits\/([^/]+)\/?$/.exec(pathname);
  if (visit && isVisitId(visit[1])) return { page: visitPage, nav: "visits", params: { id: visit[1] } };
  if (pathname === "/plates" || pathname === "/stats") return { page: platesPage, nav: "plates", params: {} };
  if (pathname === "/replay") return { page: replayPage, nav: "replay", params: {} };
  if (pathname === "/settings") return { page: settingsPage, nav: "settings", params: {} };
  return null;
}

let cleanup = null;
let renderCount = 0;

function setTitle(title) {
  document.title = title ? `${title} · ${TITLE}` : TITLE;
}

async function render(how = {}) {
  const main = document.getElementById("main");
  if (typeof cleanup === "function") {
    try {
      cleanup();
    } catch (err) {
      console.error(err);
    }
  }
  cleanup = null;
  const count = ++renderCount;
  const url = new URL(window.location.href);
  const route = match(url.pathname);
  for (const link of document.querySelectorAll(".tabs a")) {
    if (route && link.dataset.nav === route.nav) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  clear(main);
  if (!route) {
    setTitle("Not found");
    main.append(h("h1", { text: "Page not found" }), notice("There is nothing at this address.", ""), h("a", { href: "/", text: "Go to the visits" }));
    return;
  }
  try {
    const result = await route.page.render(main, {
      params: route.params,
      query: url.searchParams,
      setTitle,
      navigate,
      isCurrent: () => count === renderCount,
      popped: Boolean(how.popped),
    });
    if (count === renderCount) cleanup = result;
    else if (typeof result === "function") result();
  } catch (err) {
    console.error(err);
    if (count !== renderCount) return;
    clear(main);
    main.append(notice(`Something went wrong showing this page: ${err && err.message ? err.message : err}`));
  }
}

/** Go to a same-origin path. options.replace replaces the history entry; options.state is kept with it. */
export function navigate(path, options = {}) {
  const current = window.location.pathname + window.location.search;
  // A replaced entry keeps where it came from; a new entry records the page it left.
  const state = options.replace
    ? { ...(window.history.state || {}), ...(options.state || {}) }
    : { ...(options.state || {}), from: current };
  if (options.replace) window.history.replaceState(state, "", path);
  else window.history.pushState(state, "", path);
  if (!options.keepScroll) window.scrollTo(0, 0);
  render();
}

function shouldHandle(link, event) {
  if (event.defaultPrevented || event.button !== 0) return false;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false;
  if (link.target && link.target !== "_self") return false;
  if (link.hasAttribute("download")) return false;
  const url = new URL(link.href, window.location.href);
  if (url.origin !== window.location.origin) return false;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/media/")) return false;
  return match(url.pathname) !== null;
}

document.addEventListener("click", (event) => {
  const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
  if (!link || !shouldHandle(link, event)) return;
  event.preventDefault();
  const url = new URL(link.href, window.location.href);
  const target = url.pathname + url.search;
  if (target === window.location.pathname + window.location.search) {
    render();
    return;
  }
  navigate(target);
});

window.addEventListener("popstate", () => {
  render({ popped: true });
});

if ("scrollRestoration" in window.history) window.history.scrollRestoration = "manual";

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js", { scope: "/", updateViaCache: "none" }).catch((err) => {
    console.warn("service worker registration failed", err);
  });
}

render();
