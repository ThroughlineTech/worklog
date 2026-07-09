// Optional AI narration (Phase 5 / ticket 25, 5.2): a UI toggle that, when ON, asks the
// api-router (via POST /api/narrate) for a prose summary of what a page just rendered. OFF by
// default - the app is data-first; narration is a thin opt-in layer. Preference persists in
// localStorage the same way theme.js does, and toggling fires a window event so a visible page
// can add/remove its narration without a reload.

import { api } from "./api.js";

const STORAGE_KEY = "worklog-narrate";
const CHANGE_EVENT = "worklog-narrate-changed";

export function narrateEnabled() {
  return localStorage.getItem(STORAGE_KEY) === "on";
}

function setEnabled(on) {
  localStorage.setItem(STORAGE_KEY, on ? "on" : "off");
  window.dispatchEvent(new CustomEvent(CHANGE_EVENT, { detail: { on } }));
}

// Let a page react to the toggle while it is visible. Returns an unsubscribe fn for teardown.
export function onNarrateChange(handler) {
  window.addEventListener(CHANGE_EVENT, handler);
  return () => window.removeEventListener(CHANGE_EVENT, handler);
}

export function mountNarrateToggle(container) {
  const wrap = document.createElement("div");
  wrap.className = "narrate-toggle";

  const btn = document.createElement("button");
  btn.type = "button";
  btn.setAttribute("aria-label", "Toggle AI narration");

  function render() {
    const on = narrateEnabled();
    btn.textContent = on ? "AI summary: on" : "AI summary: off";
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  }

  btn.addEventListener("click", () => {
    setEnabled(!narrateEnabled());
    render();
  });

  render();
  wrap.appendChild(btn);
  container.appendChild(wrap);
}

// Render (or refresh) a narration panel for `result` inside `slot`. Clears the slot first, so it
// is safe to call repeatedly (e.g. on toggle or data reload). When the toggle is OFF, it just
// clears the slot. A null narration (api-router unconfigured/unreachable) shows a quiet note and
// keeps the page's data intact - the graceful-degradation the ticket asks for.
export async function renderNarration(slot, result) {
  slot.textContent = "";
  if (!narrateEnabled()) return;

  const panel = document.createElement("div");
  panel.className = "narration-panel";
  panel.textContent = "Generating summary...";
  slot.appendChild(panel);

  let narration = null;
  try {
    const resp = await api.narrate(result);
    narration = resp && resp.narration;
  } catch (_) {
    narration = null; // network/API error -> treat as unavailable, keep the data
  }

  panel.textContent = "";
  if (narration) {
    const label = document.createElement("div");
    label.className = "narration-label";
    label.textContent = "AI summary";
    const p = document.createElement("p");
    p.className = "narration-text";
    p.textContent = narration;
    panel.appendChild(label);
    panel.appendChild(p);
  } else {
    panel.classList.add("narration-unavailable");
    panel.textContent = "AI summary unavailable (api-router not configured or unreachable).";
  }
}
