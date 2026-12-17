/* Protect Visits service worker (classic script, scope "/").
 *
 * - push: shows the notification from the payload
 *   {"title", "body", "url", "image"?, "tag"} (spec C8).
 * - notificationclick: focuses a window already on the notification's URL, or
 *   opens one.
 * - fetch: caches the app shell only (HTML, CSS, JS, icons, manifest), network
 *   first so updates show at once; /api/ and /media/ are never touched.
 */

const VERSION = "2";
const SHELL_CACHE = `pv-shell-v${VERSION}`;
const SHELL = [
  "/",
  "/css/app.css",
  "/js/app.js",
  "/js/api.js",
  "/js/dom.js",
  "/js/format.js",
  "/js/timeline.js",
  "/js/pages/visits.js",
  "/js/pages/visit.js",
  "/js/pages/plates.js",
  "/js/pages/replay.js",
  "/js/pages/settings.js",
  "/manifest.webmanifest",
  "/icons/icon.svg",
  "/icons/icon-192.png",
];
const SHELL_PATHS = new Set(SHELL);
const SPA_PATH = /^\/(?:plates|stats|replay|settings|visits\/[0-9A-Za-z]{1,64})?\/?$/;
const DEFAULT_TITLE = "Protect Visits";
const ICON = "/icons/icon-192.png";

/* Event handlers keep the worker alive with waitUntil. A synthetic event (made
 * with `new PushEvent(...)` in a test) cannot be extended, so that is tolerated. */
function keepAlive(event, promise) {
  try {
    event.waitUntil(promise);
  } catch (err) {
    // Untrusted events throw InvalidStateError; the promise still runs.
  }
  return promise;
}

/* ---- app shell ------------------------------------------------------------ */

function cacheable(response) {
  return Boolean(response) && response.ok && response.type === "basic" && !response.redirected;
}

async function precache() {
  const cache = await caches.open(SHELL_CACHE);
  await Promise.all(
    SHELL.map(async (path) => {
      try {
        const response = await fetch(path, { cache: "no-cache", credentials: "same-origin" });
        if (cacheable(response)) await cache.put(path, response);
      } catch (err) {
        // Offline or signed out while installing: that file is cached on next use.
      }
    }),
  );
}

self.addEventListener("install", (event) => {
  // Caching must never stop the worker from installing: push depends on it.
  keepAlive(event, precache().catch(() => undefined));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  keepAlive(
    event,
    (async () => {
      const names = await caches.keys();
      await Promise.all(
        names.filter((n) => n.startsWith("pv-shell-") && n !== SHELL_CACHE).map((n) => caches.delete(n)),
      );
      await self.clients.claim();
    })(),
  );
});

async function networkFirst(request, cacheKey) {
  const cache = await caches.open(SHELL_CACHE);
  try {
    const response = await fetch(request);
    if (cacheable(response)) await cache.put(cacheKey, response.clone());
    return response;
  } catch (err) {
    const cached = await cache.match(cacheKey);
    if (cached) return cached;
    throw err;
  }
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  const path = url.pathname;
  if (path.startsWith("/api/") || path.startsWith("/media/")) return; // never cached
  if (request.mode === "navigate") {
    if (!SPA_PATH.test(path)) return;
    // Every page is the same index.html; a redirect to the sign-in page passes through.
    event.respondWith(networkFirst(request, "/"));
    return;
  }
  if (SHELL_PATHS.has(path)) {
    event.respondWith(networkFirst(request, path));
  }
});

/* ---- push ----------------------------------------------------------------- */

function sameOriginPath(value, fallback) {
  if (typeof value !== "string" || !value) return fallback;
  try {
    const url = new URL(value, self.location.origin);
    if (url.origin !== self.location.origin) return fallback;
    return url.pathname + url.search + url.hash;
  } catch (err) {
    return fallback;
  }
}

function readPayload(event) {
  if (!event.data) return {};
  try {
    const data = event.data.json();
    return data && typeof data === "object" ? data : {};
  } catch (err) {
    try {
      return { body: event.data.text() };
    } catch (err2) {
      return {};
    }
  }
}

/* The options for showNotification from a payload (exported for tests via self). */
function notificationFor(payload) {
  const title = typeof payload.title === "string" && payload.title ? payload.title : DEFAULT_TITLE;
  const options = {
    body: typeof payload.body === "string" ? payload.body : "",
    icon: ICON,
    data: { url: sameOriginPath(payload.url, "/") },
  };
  if (typeof payload.tag === "string" && payload.tag) options.tag = payload.tag;
  const image = sameOriginPath(payload.image, "");
  if (image) options.image = image; // needs the Access cookie; if it fails, the text still shows
  return { title, options };
}

self.addEventListener("push", (event) => {
  const { title, options } = notificationFor(readPayload(event));
  keepAlive(event, self.registration.showNotification(title, options));
});

/* ---- notification click ------------------------------------------------------ */

async function openOrFocus(path) {
  const target = new URL(path, self.location.origin).href;
  const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  for (const client of windows) {
    if (client.url === target && "focus" in client) return client.focus();
  }
  if (self.clients.openWindow) return self.clients.openWindow(target);
  return null;
}

self.addEventListener("notificationclick", (event) => {
  const notification = event.notification;
  const path = sameOriginPath(notification && notification.data && notification.data.url, "/");
  if (notification) notification.close();
  keepAlive(event, openOrFocus(path));
});

self.pvNotificationFor = notificationFor;
