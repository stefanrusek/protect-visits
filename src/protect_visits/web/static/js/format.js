// Pure formatting helpers (no DOM), shared by the pages and the Node checks.
// Times arrive as ISO 8601 UTC strings ("2026-12-17T19:14:03Z") and are shown in
// the browser's own time zone. Every function takes an optional
// { locale, timeZone, now } so tests can pin them.

/** Milliseconds since the epoch for an ISO time, or null. Fractions beyond
 * milliseconds ("…27.123456Z") are cut, since not every engine parses them. */
export function toMs(iso) {
  if (!iso) return null;
  const text = String(iso).replace(/(\.\d{3})\d+/, "$1");
  const t = Date.parse(text);
  return Number.isNaN(t) ? null : t;
}

export function parseTime(iso) {
  const t = toMs(iso);
  return t === null ? null : new Date(t);
}

function fmt(opts, options) {
  return new Intl.DateTimeFormat(opts.locale, { timeZone: opts.timeZone, ...options });
}

function dayKey(date, opts) {
  const parts = fmt(opts, { year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(date);
  const get = (type) => parts.find((p) => p.type === type)?.value ?? "";
  return `${get("year")}-${get("month")}-${get("day")}`;
}

/** "Today", "Yesterday", "Mon, Dec 14", or "Mon, Dec 14, 2025" in another year. */
export function formatDay(iso, opts = {}) {
  const date = parseTime(iso);
  if (!date) return "";
  const now = opts.now instanceof Date ? opts.now : new Date();
  const key = dayKey(date, opts);
  if (key === dayKey(now, opts)) return "Today";
  if (key === dayKey(new Date(now.getTime() - 86400000), opts)) return "Yesterday";
  const sameYear = key.slice(0, 4) === dayKey(now, opts).slice(0, 4);
  return fmt(opts, {
    weekday: "short",
    month: "short",
    day: "numeric",
    year: sameYear ? undefined : "numeric",
  }).format(date);
}

/** "2:14 PM" (or "2:14:03 PM" with seconds: true), in the locale's own clock style. */
export function formatClock(iso, opts = {}) {
  const date = parseTime(iso);
  if (!date) return "";
  return fmt(opts, {
    hour: "numeric",
    minute: "2-digit",
    second: opts.seconds ? "2-digit" : undefined,
  }).format(date);
}

/**
 * The value of a datetime-local input ("2026-12-16T14:05") for a moment (ms since
 * the epoch) as wall-clock time in timeZone (the browser's own when not given).
 */
export function toLocalInput(ms, timeZone) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date(ms));
  const get = (type) => parts.find((p) => p.type === type)?.value ?? "";
  return `${get("year")}-${get("month")}-${get("day")}T${get("hour")}:${get("minute")}`;
}

/** "Today, 2:14 PM". */
export function formatWhen(iso, opts = {}) {
  const day = formatDay(iso, opts);
  return day ? `${day}, ${formatClock(iso, opts)}` : "";
}

/** A full local date and time with seconds, for details. */
export function formatFull(iso, opts = {}) {
  const date = parseTime(iso);
  if (!date) return "—";
  return fmt(opts, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
    timeZoneName: "short",
  }).format(date);
}

/**
 * A visit's length: "15+ min" when capped (the cap is the visit's own length),
 * "45 s" under a minute, otherwise whole minutes rounded half up ("4 min").
 */
export function formatDuration(seconds, capped = false) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return capped ? "15+ min" : "—";
  }
  const s = Math.max(0, seconds);
  if (capped) return `${Math.max(1, Math.round(s / 60))}+ min`;
  if (s < 60) return `${Math.round(s)} s`;
  return `${Math.floor(s / 60 + 0.5)} min`;
}

/** A share in [0, 1] as "67%", or "—" when there is none. */
export function formatShare(share) {
  if (share === null || share === undefined || !Number.isFinite(share)) return "—";
  return `${Math.round(share * 100)}%`;
}

export function formatConfidence(confidence) {
  if (confidence === null || confidence === undefined) return "—";
  return `${confidence}%`;
}

const DIRECTIONS = { incoming: "Incoming", outgoing: "Outgoing", unknown: "Direction unknown" };

export function directionLabel(hint) {
  return DIRECTIONS[hint] || (hint ? String(hint) : DIRECTIONS.unknown);
}

const TYPE_NAMES = { vehicle: "Vehicle", person: "Person", licensePlate: "License plate", animal: "Animal" };

export function typesLabel(types) {
  if (!Array.isArray(types) || types.length === 0) return "Detection";
  return types.map((t) => TYPE_NAMES[t] || t).join(", ");
}

/** The VAPID public key (base64url) as bytes for pushManager.subscribe. */
export function base64UrlToBytes(text) {
  const clean = String(text).trim().replace(/=+$/, "");
  const base64 = clean.replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
  const raw = atob(padded);
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
  return out;
}

/** Bytes (ArrayBuffer or typed array) as unpadded base64url. */
export function bytesToBase64Url(bytes) {
  const view = bytes instanceof ArrayBuffer ? new Uint8Array(bytes) : new Uint8Array(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let raw = "";
  for (const b of view) raw += String.fromCharCode(b);
  return btoa(raw).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** Visit ids are ULIDs; anything else is not a visit page. */
export function isVisitId(text) {
  return /^[0-9A-Za-z]{1,64}$/.test(String(text));
}
