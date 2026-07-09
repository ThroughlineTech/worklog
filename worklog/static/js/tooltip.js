// A single shared tooltip element (dataviz interaction.md: "One tooltip, every series" / the
// crosshair-and-hover layer is part of the deliverable, not an upgrade). Labels are untrusted
// data (commit subjects, project slugs from the DB) so every row is built with textContent /
// createElement, never innerHTML string concatenation.

let el = null;

function ensure() {
  if (el) return el;
  el = document.createElement("div");
  el.id = "viz-tooltip";
  document.body.appendChild(el);
  return el;
}

export function showTooltip(x, y, rows, valueTitle) {
  const node = ensure();
  node.textContent = "";

  if (valueTitle) {
    const title = document.createElement("span");
    title.className = "tt-value";
    title.textContent = valueTitle;
    node.appendChild(title);
  }

  for (const row of rows) {
    const rEl = document.createElement("div");
    rEl.className = "tt-row";
    if (row.color) {
      const key = document.createElement("span");
      key.className = "tt-key";
      key.style.background = row.color;
      rEl.appendChild(key);
    }
    const label = document.createElement("span");
    label.className = "tt-label";
    label.textContent = row.label;
    rEl.appendChild(label);
    const val = document.createElement("strong");
    val.textContent = row.value;
    val.style.marginLeft = "auto";
    rEl.appendChild(val);
    node.appendChild(rEl);
  }

  node.classList.add("visible");
  positionTooltip(x, y);
}

export function positionTooltip(x, y) {
  const node = ensure();
  const pad = 14;
  const rect = node.getBoundingClientRect();
  let left = x + pad;
  let top = y + pad;
  if (left + rect.width > window.innerWidth - 8) left = x - rect.width - pad;
  if (top + rect.height > window.innerHeight - 8) top = y - rect.height - pad;
  node.style.transform = `translate(${Math.max(4, left)}px, ${Math.max(4, top)}px)`;
}

export function hideTooltip() {
  if (el) el.classList.remove("visible");
}
