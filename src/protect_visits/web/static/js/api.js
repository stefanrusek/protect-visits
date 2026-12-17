// JSON API client. Every request is same-origin and carries the Cloudflare Access
// cookie (credentials: "same-origin"). Errors become ApiError with a polite message.

export class ApiError extends Error {
  constructor(status, message, detail = null) {
    super(message);
    this.name = "ApiError";
    this.status = status; // HTTP status, or 0 when the server could not be reached
    this.detail = detail; // the API's {"detail"} text, when there was one
  }
}

const SIGNED_OUT =
  "Your sign-in seems to have expired. Reload the page to sign in again.";

function messageFor(status, detail) {
  if (status === 403) return SIGNED_OUT;
  if (status === 404) return detail || "Not found.";
  if (status >= 500) return "The server had a problem. Please try again in a moment.";
  return detail || `The request failed (HTTP ${status}).`;
}

/**
 * fetch a JSON API path. Returns the parsed body, or null for 204.
 * options: method, body (an object, sent as JSON), signal.
 */
export async function api(path, options = {}) {
  const init = {
    method: options.method || "GET",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    signal: options.signal,
  };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (err) {
    if (err && err.name === "AbortError") throw err;
    // A network failure, or a redirect to the Access login page on another origin.
    throw new ApiError(0, "Can't reach Protect Visits. Check your connection, then try again.");
  }
  if (response.status === 204) return null;
  const type = response.headers.get("Content-Type") || "";
  let data = null;
  if (type.includes("json")) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  }
  if (!response.ok) {
    const detail = data && typeof data.detail === "string" ? data.detail : null;
    throw new ApiError(response.status, messageFor(response.status, detail), detail);
  }
  if (data === null) {
    // A 200 that is not JSON is almost always a sign-in page served in its place.
    throw new ApiError(response.status, SIGNED_OUT);
  }
  return data;
}

/** Build a query string from an object, leaving out empty values. */
export function query(params) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === "") continue;
    q.set(k, String(v));
  }
  const text = q.toString();
  return text ? `?${text}` : "";
}
