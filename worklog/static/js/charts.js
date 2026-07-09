// Shared chart primitives, built directly against the dataviz skill's reference palette
// (worklog/static/css/tokens.css) and mark specs. Everything here is plain SVG/HTML + the
// shared tooltip singleton (tooltip.js) - no charting library is vendored because these five
// pages only need bars, a line/sparkline, and a heatmap grid; hand-rolling ~250 lines of SVG
// keeps the "build-free vanilla JS" promise honest instead of vendoring a big dependency for a
// handful of chart types. If a future page needs richer chart types, vendoring a library into
// this same static/js/ tree (no build step, one <script> tag) is the documented escape hatch.

import { showTooltip, positionTooltip, hideTooltip } from "./tooltip.js";

// ------------------------------------------------------------------------------ color helpers

export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function isDarkTheme() {
  const attr = document.documentElement.getAttribute("data-theme");
  if (attr === "dark") return true;
  if (attr === "light") return false;
  return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
}

// Sequential ramp (magnitude). One hue, 7 quantized bins across the documented 100->700 steps.
// "flips anchor in dark" (dataviz color-formula.md): in light mode the near-surface end is the
// palest step (recedes into the light surface at zero); in dark mode that would glow instead of
// recede, so the ramp is walked in reverse - near-zero uses the darkest (near-black-blue) step,
// which blends toward the dark surface, and the max end uses the palest/brightest step, which
// pops against a dark surface.
const SEQ_LIGHT = ["--seq-100", "--seq-200", "--seq-300", "--seq-400", "--seq-500", "--seq-600", "--seq-700"];
const SEQ_DARK = [...SEQ_LIGHT].reverse();

export function sequentialSteps() {
  return (isDarkTheme() ? SEQ_DARK : SEQ_LIGHT).map(cssVar);
}

export function sequentialColor(value, max) {
  if (!max || value === null || value === undefined || value <= 0) return cssVar("--surface-1");
  const steps = isDarkTheme() ? SEQ_DARK : SEQ_LIGHT;
  const frac = Math.min(1, value / max);
  const idx = Math.min(steps.length - 1, Math.floor(frac * steps.length));
  return cssVar(steps[idx]);
}

// ------------------------------------------------------------------------------- chart card

// A <figure class="chart-card"> with a title, optional caption, and the accessibility twin
// every chart needs: a "Table view" toggle (dataviz components.md Tier 0). `buildTable` is
// called lazily (only once, on first toggle) and must return an HTMLTableElement.
export function chartCard(container, { title, caption, buildTable }) {
  const card = document.createElement("figure");
  card.className = "chart-card";

  const head = document.createElement("div");
  head.className = "chart-head";
  const h3 = document.createElement("h3");
  h3.textContent = title;
  head.appendChild(h3);

  if (caption) {
    const cap = document.createElement("span");
    cap.className = "chart-caption";
    cap.textContent = caption;
    head.appendChild(cap);
  }

  const body = document.createElement("div");
  body.className = "chart-body";

  const tableWrap = document.createElement("div");
  tableWrap.className = "chart-table-wrap";
  tableWrap.hidden = true;

  if (buildTable) {
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "table-toggle";
    toggle.textContent = "Table view";
    let built = false;
    toggle.addEventListener("click", () => {
      const showingTable = tableWrap.hidden;
      if (showingTable && !built) {
        tableWrap.appendChild(buildTable());
        built = true;
      }
      tableWrap.hidden = !showingTable ? true : false;
      body.hidden = showingTable;
      toggle.textContent = showingTable ? "Chart view" : "Table view";
    });
    head.appendChild(toggle);
  }

  card.appendChild(head);
  card.appendChild(body);
  card.appendChild(tableWrap);
  container.appendChild(card);
  return { card, body };
}

// ----------------------------------------------------------------------------------- legend

// A legend is always present for >= 2 series; a single series needs no legend box (the title
// already names it) - dataviz marks-and-anatomy.md.
export function legend(container, entries) {
  if (!entries || entries.length < 2) return;
  const row = document.createElement("div");
  row.className = "legend";
  for (const e of entries) {
    const sw = document.createElement("span");
    sw.className = "swatch";
    const dot = document.createElement("span");
    dot.className = "dot";
    dot.style.background = e.color;
    sw.appendChild(dot);
    const label = document.createElement("span");
    label.textContent = e.label;
    sw.appendChild(label);
    row.appendChild(sw);
  }
  container.appendChild(row);
}

export function scaleLegend(container, { min, max, fmt = String }) {
  const row = document.createElement("div");
  row.className = "legend scale-legend";
  const steps = sequentialSteps();
  const ramp = document.createElement("span");
  ramp.className = "swatch";
  const track = document.createElement("span");
  track.style.display = "inline-flex";
  track.style.borderRadius = "3px";
  track.style.overflow = "hidden";
  for (const s of steps) {
    const seg = document.createElement("span");
    seg.style.width = "12px";
    seg.style.height = "9px";
    seg.style.background = s;
    track.appendChild(seg);
  }
  ramp.appendChild(track);
  row.appendChild(ramp);
  const label = document.createElement("span");
  label.textContent = `${fmt(min)} -> ${fmt(max)}`;
  row.appendChild(label);
  container.appendChild(row);
}

// ------------------------------------------------------------------------------- empty state

export function emptyState(container, message) {
  const div = document.createElement("div");
  div.className = "chart-empty";
  div.textContent = message;
  container.appendChild(div);
}

// ----------------------------------------------------------------------------------- table

export function dataTable(columns, rows) {
  // columns: [{key, label, num?}]; rows: array of plain objects.
  const table = document.createElement("table");
  table.className = "data-table";
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const c of columns) {
    const th = document.createElement("th");
    th.textContent = c.label;
    if (c.num) th.classList.add("num");
    headRow.appendChild(th);
  }
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  for (const r of rows) {
    const tr = document.createElement("tr");
    for (const c of columns) {
      const td = document.createElement("td");
      const v = typeof c.value === "function" ? c.value(r) : r[c.key];
      if (c.num) td.classList.add("num");
      if (c.render) {
        c.render(td, r);
      } else {
        td.textContent = v === null || v === undefined ? "-" : v;
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  return table;
}

// -------------------------------------------------------------------------------- sparkline

// The stat-tile "trend" figure: a 12+ point sparkline, de-emphasis-hue area wash + accent
// line, an end-dot with a surface ring, and a crosshair-driven tooltip (dataviz
// marks-and-anatomy.md / interaction.md). `points`: [{label, value}], oldest first.
export function sparkline(container, points, { color, height = 44, valueFmt = String } = {}) {
  const accent = color || cssVar("--series-1");
  const w = 220;
  const h = height;
  const padY = 6;
  container.textContent = "";
  if (!points || points.length === 0) {
    emptyState(container, "No activity in this window.");
    return;
  }
  const values = points.map((p) => p.value);
  const max = Math.max(1, ...values);
  const min = 0;
  const n = points.length;
  const xAt = (i) => (n === 1 ? w / 2 : (i / (n - 1)) * w);
  const yAt = (v) => h - padY - ((v - min) / (max - min || 1)) * (h - padY * 2);

  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("width", "100%");
  svg.setAttribute("height", String(h));
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "Commits per day trend");

  const linePts = points.map((p, i) => `${xAt(i)},${yAt(p.value)}`).join(" ");
  const areaPts = `0,${h} ${linePts} ${w},${h}`;

  const area = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
  area.setAttribute("points", areaPts);
  area.setAttribute("fill", accent);
  area.setAttribute("opacity", "0.10");
  svg.appendChild(area);

  const line = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
  line.setAttribute("points", linePts);
  line.setAttribute("fill", "none");
  line.setAttribute("stroke", accent);
  line.setAttribute("stroke-width", "2");
  line.setAttribute("stroke-linejoin", "round");
  line.setAttribute("stroke-linecap", "round");
  svg.appendChild(line);

  const lastIdx = n - 1;
  const dot = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  dot.setAttribute("cx", String(xAt(lastIdx)));
  dot.setAttribute("cy", String(yAt(points[lastIdx].value)));
  dot.setAttribute("r", "4");
  dot.setAttribute("fill", accent);
  dot.setAttribute("stroke", cssVar("--surface-1"));
  dot.setAttribute("stroke-width", "2");
  svg.appendChild(dot);

  // Crosshair + hit layer: a transparent rect per point wide enough to be a comfortable hit
  // target (interaction.md: hit target bigger than the mark).
  const hitW = n === 1 ? w : w / n;
  points.forEach((p, i) => {
    const hit = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    hit.setAttribute("x", String(xAt(i) - hitW / 2));
    hit.setAttribute("y", "0");
    hit.setAttribute("width", String(hitW));
    hit.setAttribute("height", String(h));
    hit.setAttribute("fill", "transparent");
    hit.style.cursor = "crosshair";
    hit.addEventListener("pointerenter", (e) => {
      showTooltip(e.clientX, e.clientY, [{ label: p.label, value: valueFmt(p.value), color: accent }]);
    });
    hit.addEventListener("pointermove", (e) => positionTooltip(e.clientX, e.clientY));
    hit.addEventListener("pointerleave", hideTooltip);
    hit.addEventListener("focus", () => {
      const rect = hit.getBoundingClientRect();
      showTooltip(rect.left, rect.top, [{ label: p.label, value: valueFmt(p.value), color: accent }]);
    });
    hit.addEventListener("blur", hideTooltip);
    hit.tabIndex = 0;
    svg.appendChild(hit);
  });

  container.appendChild(svg);
}

// -------------------------------------------------------------------------------- bar chart

// Vertical bar chart, single or grouped series. `series`: [{label, color, values: [{label,
// value}]}]. Bars are capped at 24px, 4px rounded data-end / square baseline, 2px surface gaps
// between adjacent bars (dataviz marks-and-anatomy.md).
export function barChart(container, { categories, series, height = 180, valueFmt = String, onBarClick }) {
  container.textContent = "";
  if (!categories || categories.length === 0) {
    emptyState(container, "No data in this window.");
    return;
  }
  const w = Math.max(320, categories.length * Math.max(28, 70 / series.length));
  const h = height;
  const padL = 40;
  const padB = 20;
  const padT = 10;
  const plotW = w - padL - 8;
  const plotH = h - padB - padT;

  const allValues = series.flatMap((s) => s.values.map((v) => v.value));
  const maxRaw = Math.max(1, ...allValues);
  const niceMax = niceCeiling(maxRaw);

  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("width", "100%");
  svg.setAttribute("height", String(h));
  svg.setAttribute("role", "img");

  // gridlines + y ticks (hairline, recessive, solid - never dashed)
  const ticks = 4;
  for (let t = 0; t <= ticks; t++) {
    const val = (niceMax / ticks) * t;
    const y = padT + plotH - (val / niceMax) * plotH;
    const gl = document.createElementNS("http://www.w3.org/2000/svg", "line");
    gl.setAttribute("x1", String(padL));
    gl.setAttribute("x2", String(w - 4));
    gl.setAttribute("y1", String(y));
    gl.setAttribute("y2", String(y));
    gl.setAttribute("stroke", cssVar("--gridline"));
    gl.setAttribute("stroke-width", "1");
    svg.appendChild(gl);
    const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
    label.setAttribute("x", String(padL - 6));
    label.setAttribute("y", String(y + 3));
    label.setAttribute("text-anchor", "end");
    label.setAttribute("font-size", "10");
    label.setAttribute("fill", cssVar("--text-muted"));
    label.textContent = compactTick(val);
    svg.appendChild(label);
  }

  const groupW = plotW / categories.length;
  const barGap = 2; // 2px surface gap between adjacent bars
  const barW = Math.min(24, (groupW - barGap * (series.length + 1)) / series.length);

  categories.forEach((cat, ci) => {
    series.forEach((s, si) => {
      const point = s.values[ci];
      const val = point ? point.value : 0;
      const barH = (val / niceMax) * plotH;
      const x = padL + ci * groupW + barGap + si * (barW + barGap);
      const y = padT + plotH - barH;
      const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
      rect.setAttribute("x", String(x));
      rect.setAttribute("y", String(Math.max(padT, y)));
      rect.setAttribute("width", String(Math.max(1, barW)));
      rect.setAttribute("height", String(Math.max(0, barH)));
      rect.setAttribute("rx", "4");
      rect.setAttribute("fill", s.color);
      rect.classList.add("bar-mark");
      if (onBarClick) {
        rect.style.cursor = "pointer";
        rect.addEventListener("click", () => onBarClick(cat, s));
      }
      rect.addEventListener("pointerenter", (e) => {
        rect.setAttribute("opacity", "0.82");
        showTooltip(e.clientX, e.clientY, [
          { label: s.label || cat, value: valueFmt(val), color: s.color },
        ], cat);
      });
      rect.addEventListener("pointermove", (e) => positionTooltip(e.clientX, e.clientY));
      rect.addEventListener("pointerleave", () => {
        rect.removeAttribute("opacity");
        hideTooltip();
      });
      rect.tabIndex = 0;
      svg.appendChild(rect);
    });

    if (categories.length <= 24) {
      const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
      label.setAttribute("x", String(padL + ci * groupW + groupW / 2));
      label.setAttribute("y", String(h - 4));
      label.setAttribute("text-anchor", "middle");
      label.setAttribute("font-size", "9.5");
      label.setAttribute("fill", cssVar("--text-muted"));
      label.textContent = cat.length > 8 ? cat.slice(0, 7) + "..." : cat;
      svg.appendChild(label);
    }
  });

  // baseline
  const baseline = document.createElementNS("http://www.w3.org/2000/svg", "line");
  baseline.setAttribute("x1", String(padL));
  baseline.setAttribute("x2", String(w - 4));
  baseline.setAttribute("y1", String(padT + plotH));
  baseline.setAttribute("y2", String(padT + plotH));
  baseline.setAttribute("stroke", cssVar("--baseline"));
  baseline.setAttribute("stroke-width", "1");
  svg.appendChild(baseline);

  container.appendChild(svg);
}

function niceCeiling(v) {
  if (v <= 0) return 1;
  const mag = Math.pow(10, Math.floor(Math.log10(v)));
  const norm = v / mag;
  let niceNorm;
  if (norm <= 1) niceNorm = 1;
  else if (norm <= 2) niceNorm = 2;
  else if (norm <= 5) niceNorm = 5;
  else niceNorm = 10;
  return niceNorm * mag;
}

function compactTick(v) {
  if (v >= 1000) return `${(v / 1000).toFixed(v % 1000 === 0 ? 0 : 1)}K`;
  return String(Math.round(v));
}

// ---------------------------------------------------------------------------- heatmap grid

// Generic row x col intensity grid (Timeline/Gantt uses project rows x day/week/month
// columns; Simultaneity uses project rows x project columns). Sequential single-hue per cell
// (dataviz choosing-a-form.md: "Compare magnitude ... heatmap for a grid -> sequential").
export function heatmapGrid(
  container,
  { rowKeys, colKeys, getValue, rowLabel = (k) => k, colLabel = (k) => k, onRowClick, onColClick,
    tooltipFor, maxValue, cellWidth = 26, cellClass }
) {
  container.textContent = "";
  if (!rowKeys.length || !colKeys.length) {
    emptyState(container, "No overlapping activity in this window.");
    return;
  }
  const max = maxValue ?? Math.max(1, ...rowKeys.flatMap((r) => colKeys.map((c) => getValue(r, c) || 0)));

  const grid = document.createElement("div");
  grid.className = "heatmap-grid";
  grid.style.gridTemplateColumns = `140px repeat(${colKeys.length}, minmax(${cellWidth}px, 1fr))`;

  grid.appendChild(document.createElement("div")); // corner

  for (const c of colKeys) {
    const el = document.createElement("div");
    el.className = "heatmap-colhead";
    el.textContent = colLabel(c);
    el.title = colLabel(c);
    if (onColClick) {
      el.classList.add("clickable");
      el.addEventListener("click", () => onColClick(c));
    }
    grid.appendChild(el);
  }

  for (const r of rowKeys) {
    const rh = document.createElement("div");
    rh.className = "heatmap-rowhead";
    rh.textContent = rowLabel(r);
    rh.title = rowLabel(r);
    if (onRowClick) {
      rh.classList.add("clickable");
      rh.addEventListener("click", () => onRowClick(r));
    }
    grid.appendChild(rh);

    for (const c of colKeys) {
      const v = getValue(r, c);
      const cell = document.createElement("div");
      cell.className = "heatmap-cell";
      cell.tabIndex = 0;
      if (cellClass) {
        const extra = cellClass(r, c, v);
        if (extra) cell.classList.add(extra);
      }
      if (v === null || v === undefined) {
        cell.classList.add("heatmap-cell-na");
      } else {
        cell.style.background = sequentialColor(v, max);
      }
      const showCellTooltip = (x, y) => {
        const rows = tooltipFor ? tooltipFor(r, c, v) : [{ label: `${rowLabel(r)} / ${colLabel(c)}`, value: String(v ?? 0) }];
        showTooltip(x, y, rows);
      };
      cell.addEventListener("pointerenter", (e) => showCellTooltip(e.clientX, e.clientY));
      cell.addEventListener("pointermove", (e) => positionTooltip(e.clientX, e.clientY));
      cell.addEventListener("pointerleave", hideTooltip);
      cell.addEventListener("focus", () => {
        const rect = cell.getBoundingClientRect();
        showCellTooltip(rect.left, rect.top);
      });
      cell.addEventListener("blur", hideTooltip);
      grid.appendChild(cell);
    }
  }

  container.appendChild(grid);
}
