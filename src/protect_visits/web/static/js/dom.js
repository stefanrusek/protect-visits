// Small DOM helpers. Everything is built with createElement and textContent, never
// innerHTML, and no element gets a style attribute (the CSP forbids inline styles;
// positions are set through the CSSOM, element.style.x = ..., which the CSP allows).

/**
 * Create an element.
 * attrs: class, text, dataset (object), on (object of event handlers), any other
 * attribute (false/null/undefined skip it, true sets it empty).
 * children: nodes, strings, numbers, arrays of those; null/false are skipped.
 */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (name === "class") {
      el.className = Array.isArray(value) ? value.filter(Boolean).join(" ") : value;
    } else if (name === "text") {
      el.textContent = String(value);
    } else if (name === "dataset") {
      for (const [k, v] of Object.entries(value)) el.dataset[k] = String(v);
    } else if (name === "on") {
      for (const [type, handler] of Object.entries(value)) el.addEventListener(type, handler);
    } else if (name === "style") {
      throw new Error("style attributes are not allowed (CSP); use classes or element.style");
    } else if (value === true) {
      el.setAttribute(name, "");
    } else {
      el.setAttribute(name, String(value));
    }
  }
  append(el, children);
  return el;
}

export function append(parent, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return parent;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

/** A notice paragraph: kind is "error", "warn", "ok" or "" (plain). */
export function notice(message, kind = "error", ...extra) {
  return h("p", { class: ["notice", kind ? `notice-${kind}` : ""], role: kind === "error" ? "alert" : null }, message, ...extra);
}

let toastTimer = 0;

/** Show a short message at the bottom of the screen. */
export function toast(message, ms = 4000) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, ms);
}
