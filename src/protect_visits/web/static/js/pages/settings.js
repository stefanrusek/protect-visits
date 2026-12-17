// Settings page (/settings): Web Push notifications for this device.

import { api, ApiError } from "../api.js";
import { h, clear, notice } from "../dom.js";
import { base64UrlToBytes, bytesToBase64Url } from "../format.js";

function supported() {
  return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
}

async function registration() {
  // The registration made by app.js; `ready` waits until it is active.
  let timer = 0;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error("The app's background worker isn't ready. Reload the page and try again.")),
      10000,
    );
  });
  try {
    return await Promise.race([navigator.serviceWorker.ready, timeout]);
  } finally {
    clearTimeout(timer);
  }
}

async function currentSubscription() {
  const reg = await registration();
  return reg.pushManager.getSubscription();
}

function sameKey(subscription, publicKey) {
  const key = subscription.options && subscription.options.applicationServerKey;
  if (!key) return true; // unknown: assume it matches
  return bytesToBase64Url(key) === String(publicKey).replace(/=+$/, "");
}

async function saveOnServer(subscription) {
  await api("/api/push/subscriptions", { method: "POST", body: subscription.toJSON() });
}

async function subscribe() {
  const permission = await Notification.requestPermission();
  if (permission !== "granted") {
    throw new Error(
      permission === "denied"
        ? "Notifications are blocked for this site. Allow them in the browser's site settings, then try again."
        : "Notifications weren't allowed, so nothing was changed.",
    );
  }
  const reg = await registration();
  const { public_key: publicKey } = await api("/api/push/vapid-public-key");
  let subscription = await reg.pushManager.getSubscription();
  if (subscription && !sameKey(subscription, publicKey)) {
    await subscription.unsubscribe();
    subscription = null;
  }
  if (!subscription) {
    subscription = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: base64UrlToBytes(publicKey),
    });
  }
  await saveOnServer(subscription);
  return subscription;
}

async function unsubscribe(subscription) {
  try {
    await api("/api/push/subscriptions", { method: "DELETE", body: { endpoint: subscription.endpoint } });
  } finally {
    await subscription.unsubscribe();
  }
}

function describe(err) {
  if (err instanceof ApiError) return err.message;
  if (err && err.name === "NotAllowedError") {
    return "The browser didn't allow notifications. Check this site's notification setting and try again.";
  }
  if (err && err.name === "AbortError") {
    return "The browser's push service couldn't be reached. Check your connection and try again.";
  }
  return err && err.message ? err.message : String(err);
}

export async function render(main, ctx) {
  ctx.setTitle("Settings");
  const statusLine = h("p", { class: "status-line", id: "push-status", role: "status", text: "Checking…" });
  const help = h("p", { class: "muted" });
  const enable = h("button", { type: "button", class: "btn btn-primary", id: "push-enable", text: "Turn on notifications", hidden: true });
  const disable = h("button", { type: "button", class: "btn", id: "push-disable", text: "Turn off notifications", hidden: true });
  const test = h("button", { type: "button", class: "btn", id: "push-test", text: "Send a test notification", hidden: true });
  const result = h("div", { id: "push-result", "aria-live": "polite" });
  main.append(
    h("h1", { text: "Settings" }),
    h(
      "section",
      { class: "panel" },
      h("h2", { text: "Notifications on this device" }),
      h("p", { text: "Get one notification when a visit's videos are ready. Tapping it opens the visit." }),
      statusLine,
      help,
      h("div", { class: "btn-row" }, enable, disable, test),
      result,
    ),
  );

  let subscription = null;
  let busy = false;

  function setStatus(kind, text, helpText = "") {
    statusLine.className = `status-line status-${kind}`;
    statusLine.textContent = text;
    help.textContent = helpText;
    help.hidden = !helpText;
  }

  function showResult(message, kind) {
    clear(result);
    if (message) result.append(notice(message, kind));
  }

  function update() {
    enable.disabled = busy;
    disable.disabled = busy;
    test.disabled = busy;
    if (!supported()) {
      setStatus(
        "blocked",
        "This browser can't receive notifications.",
        "On an iPhone or iPad, add Protect Visits to the Home Screen first and open it from there.",
      );
      enable.hidden = disable.hidden = test.hidden = true;
      return;
    }
    const permission = Notification.permission;
    if (subscription && permission === "granted") {
      setStatus("on", "Notifications are on for this device.");
      enable.hidden = true;
      disable.hidden = false;
      test.hidden = false;
    } else if (permission === "denied") {
      setStatus(
        "blocked",
        "Notifications are blocked for this site.",
        "Allow notifications for this site in the browser's settings, then come back here.",
      );
      enable.hidden = true;
      disable.hidden = !subscription;
      test.hidden = true;
    } else {
      setStatus("off", "Notifications are off for this device.");
      enable.hidden = false;
      disable.hidden = true;
      test.hidden = true;
    }
  }

  async function run(action) {
    if (busy) return;
    busy = true;
    update();
    try {
      await action();
    } catch (err) {
      showResult(describe(err), "error");
    } finally {
      busy = false;
      if (ctx.isCurrent()) update();
    }
  }

  enable.addEventListener("click", () =>
    run(async () => {
      showResult("", "");
      subscription = await subscribe();
      showResult("Notifications are on. Send a test to check they arrive.", "ok");
    }),
  );
  disable.addEventListener("click", () =>
    run(async () => {
      showResult("", "");
      if (subscription) await unsubscribe(subscription);
      subscription = null;
      showResult("Notifications are off for this device.", "");
    }),
  );
  test.addEventListener("click", () =>
    run(async () => {
      showResult("Sending…", "");
      if (!subscription) return;
      let answer;
      try {
        answer = await api("/api/push/test", { method: "POST", body: { endpoint: subscription.endpoint } });
      } catch (err) {
        if (!(err instanceof ApiError && err.status === 404)) throw err;
        // The server forgot this device (for example after a restore): register it again.
        await saveOnServer(subscription);
        answer = await api("/api/push/test", { method: "POST", body: { endpoint: subscription.endpoint } });
      }
      if (answer.ok) {
        showResult("Test sent. It should arrive within a few seconds.", "ok");
      } else if (answer.outcome === "removed") {
        subscription = null;
        showResult("The push service says this device's subscription has expired. Turn notifications on again.", "error");
      } else {
        const why = answer.error || (answer.status ? `HTTP ${answer.status}` : "no answer");
        showResult(`The push service didn't accept the test (${why}). Please try again later.`, "error");
      }
    }),
  );

  if (supported()) {
    try {
      subscription = await currentSubscription();
      if (subscription && Notification.permission === "granted") {
        // Keep the server's copy in step (it is stored by endpoint, so this is idempotent).
        saveOnServer(subscription).catch((err) => {
          if (ctx.isCurrent()) showResult(`This device couldn't be registered with the server: ${describe(err)}`, "error");
        });
      }
    } catch (err) {
      showResult(describe(err), "error");
    }
  }
  if (!ctx.isCurrent()) return null;
  update();
  return null;
}
