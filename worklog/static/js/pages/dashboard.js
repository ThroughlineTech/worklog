// Page 1: Dashboard - "last N days": active-project cards, hours, sparklines, top commits +
// open tickets (docs/WORKFLOW.md Section 7). Data source: GET /api/recent (ranked project
// list + top_subjects + open_tickets), GET /api/hours?by=project (all-time hours per project -
// see the judgment-call note below), GET /api/timeline (day rows, used only to build each
// card's sparkline).

import { api } from "../api.js";
import { sparkline, cssVar, emptyState } from "../charts.js";
import { selectControl, textControl } from "../filters.js";
import { compactNumber, hoursFmt } from "../format.js";
import { navigate } from "../router.js";
import { renderNarration, onNarrateChange } from "../narration.js";

export function renderDashboard(params, query, root) {
  let cancelled = false;
  let days = Number(query.days) || 14;
  let author = query.author || "dan";

  const title = document.createElement("h2");
  title.className = "page-title";
  title.textContent = "Dashboard";
  root.appendChild(title);

  const sub = document.createElement("p");
  sub.className = "page-sub";
  sub.textContent = "Active projects, ranked by recent focus.";
  root.appendChild(sub);

  const filterRow = document.createElement("div");
  filterRow.className = "filter-row";
  root.appendChild(filterRow);

  const status = document.createElement("span");
  status.className = "filter-status";

  const body = document.createElement("div");
  root.appendChild(body);

  // Narration (ticket 25): a slot below the data. renderNarration is a no-op while the header's
  // "AI summary" toggle is off (the default). `lastRows` lets the toggle re-narrate the data
  // already on screen without a reload.
  const narrateSlot = document.createElement("div");
  root.appendChild(narrateSlot);
  let lastRows = null;
  const unsubNarrate = onNarrateChange(() => {
    if (lastRows) renderNarration(narrateSlot, lastRows);
    else narrateSlot.textContent = "";
  });

  selectControl(filterRow, {
    labelText: "Last",
    options: [["7", "7 days"], ["14", "14 days"], ["30", "30 days"], ["60", "60 days"], ["90", "90 days"]],
    value: String(days),
    onChange: (v) => {
      days = Number(v);
      load();
    },
  });

  textControl(filterRow, {
    labelText: "Author",
    value: author,
    placeholder: "dan",
    debounceMs: 400,
    onChange: (v) => {
      author = v || "dan";
      load();
    },
  });

  const spacer = document.createElement("div");
  spacer.className = "spacer";
  filterRow.appendChild(spacer);
  filterRow.appendChild(status);

  async function load() {
    status.textContent = "Loading...";
    body.textContent = "";
    narrateSlot.textContent = "";
    lastRows = null;

    let recentRows, hoursRows, timelineRows;
    try {
      const until = new Date();
      const since = new Date();
      since.setDate(since.getDate() - (days - 1));
      const isoDate = (d) => d.toISOString().slice(0, 10);

      [recentRows, hoursRows, timelineRows] = await Promise.all([
        api.recent(days, author),
        api.hours("project"),
        api.timeline(isoDate(since), isoDate(until)),
      ]);
    } catch (err) {
      if (cancelled) return;
      status.textContent = "";
      const e = document.createElement("div");
      e.className = "error-note";
      e.textContent = `Could not load dashboard data: ${err.message}`;
      body.appendChild(e);
      return;
    }
    if (cancelled) return;
    status.textContent = `${recentRows.length} active project${recentRows.length === 1 ? "" : "s"}`;

    if (recentRows.length === 0) {
      emptyState(body, `No activity for "${author}" in the last ${days} days.`);
      lastRows = recentRows;
      renderNarration(narrateSlot, recentRows);
      return;
    }

    const hoursByProject = new Map(hoursRows.map((r) => [r.project_slug, r.hours]));

    // Per-project day series for the sparkline, day granularity straight from /api/timeline
    // (no re-bucketing needed here - the window is small and the card sparkline wants the
    // finest resolution available).
    const seriesByProject = new Map();
    for (const row of timelineRows) {
      if (!seriesByProject.has(row.project_slug)) seriesByProject.set(row.project_slug, new Map());
      seriesByProject.get(row.project_slug).set(row.bucket, (seriesByProject.get(row.project_slug).get(row.bucket) || 0) + row.commits);
    }

    const dayList = [];
    {
      const d = new Date();
      d.setDate(d.getDate() - (days - 1));
      for (let i = 0; i < days; i++) {
        dayList.push(d.toISOString().slice(0, 10));
        d.setDate(d.getDate() + 1);
      }
    }

    const grid = document.createElement("div");
    grid.className = "card-grid";
    body.appendChild(grid);

    const accent = cssVar("--series-1");

    for (const proj of recentRows) {
      const card = document.createElement("div");
      card.className = "stat-card";

      const h3 = document.createElement("h3");
      const link = document.createElement("a");
      link.href = "#/project/" + encodeURIComponent(proj.project_slug);
      link.textContent = proj.project_slug;
      h3.appendChild(link);
      if (proj.open_tickets > 0) {
        h3.appendChild(document.createTextNode(" "));
        const badge = document.createElement("span");
        badge.className = "badge open-tickets";
        badge.textContent = `${proj.open_tickets} open`;
        badge.style.marginLeft = "8px";
        h3.appendChild(badge);
      }
      card.appendChild(h3);

      const statRow = document.createElement("div");
      statRow.className = "stat-row";
      const stats = [
        ["Commits", compactNumber(proj.commits)],
        ["Active days", compactNumber(proj.active_days)],
        ["Churn", compactNumber(proj.churn)],
        ["Hours (all-time)", hoursFmt(hoursByProject.get(proj.project_slug))],
      ];
      for (const [label, value] of stats) {
        const fig = document.createElement("div");
        fig.className = "stat-figure";
        const v = document.createElement("span");
        v.className = "value";
        v.textContent = value;
        const l = document.createElement("span");
        l.className = "label";
        l.textContent = label;
        fig.appendChild(v);
        fig.appendChild(l);
        statRow.appendChild(fig);
      }
      card.appendChild(statRow);

      const sparkContainer = document.createElement("div");
      card.appendChild(sparkContainer);
      const series = seriesByProject.get(proj.project_slug) || new Map();
      const points = dayList.map((d) => ({ label: d, value: series.get(d) || 0 }));
      sparkline(sparkContainer, points, { color: accent, valueFmt: (v) => `${v} commit${v === 1 ? "" : "s"}` });

      if (proj.top_subjects && proj.top_subjects.length) {
        const ul = document.createElement("ul");
        ul.className = "subject-list";
        for (const s of proj.top_subjects) {
          const li = document.createElement("li");
          li.textContent = s;
          li.title = s;
          ul.appendChild(li);
        }
        card.appendChild(ul);
      }

      card.addEventListener("click", (e) => {
        if (e.target.tagName === "A") return;
        navigate("/project/" + encodeURIComponent(proj.project_slug));
      });
      card.style.cursor = "pointer";

      grid.appendChild(card);
    }

    lastRows = recentRows;
    renderNarration(narrateSlot, recentRows);
  }

  load();

  return () => {
    cancelled = true;
    unsubNarrate();
  };
}
