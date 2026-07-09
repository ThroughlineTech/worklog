// Page 4: Simultaneity - project x project co-occurrence heatmap for a chosen span ("what
// overlapped"), docs/WORKFLOW.md Section 7. Data source: GET /api/simultaneous?by=&since=&until=.
//
// JUDGMENT CALL - matrix symmetry: worklog/query.py's simultaneous() docstring + the
// v_cooccurrence view SQL (`a.project_slug < b.project_slug`) both confirm `cooccurrence` is
// an UPPER-TRIANGULAR list (project_a always < project_b lexicographically) - it is not a full
// symmetric grid. This page mirrors each pair (a,b)+(b,a) into a lookup map so the rendered
// heatmap is a full square matrix, and fills the diagonal (a project against itself, which the
// API never returns - v_cooccurrence's join is a.project_slug < b.project_slug, so a==a is
// excluded by construction) with that project's own total active days in the window, summed
// from `buckets`. The diagonal gets a hairline ring (`.heatmap-cell-diag`) so it reads as "this
// project's own activity," not another co-occurrence pair.

import { api } from "../api.js";
import { chartCard, heatmapGrid, scaleLegend, dataTable, emptyState } from "../charts.js";
import { dateRangeControl, buttonGroup } from "../filters.js";
import { navigate } from "../router.js";

export function renderSimultaneity(params, query, root) {
  let cancelled = false;
  let by = query.by || "week";
  let range = { since: null, until: null };

  const title = document.createElement("h2");
  title.className = "page-title";
  title.textContent = "Simultaneity";
  root.appendChild(title);

  const sub = document.createElement("p");
  sub.className = "page-sub";
  sub.textContent = "Which projects were worked on the same day, for the chosen span.";
  root.appendChild(sub);

  const filterRow = document.createElement("div");
  filterRow.className = "filter-row";
  root.appendChild(filterRow);

  const status = document.createElement("span");
  status.className = "filter-status";

  const body = document.createElement("div");
  root.appendChild(body);

  buttonGroup(filterRow, {
    labelText: "Bucket",
    options: [["day", "Day"], ["week", "Week"], ["month", "Month"]],
    value: by,
    onChange: (v) => {
      by = v;
      load();
    },
  });

  dateRangeControl(filterRow, {
    presets: [[90, "90d"], [180, "180d"], [365, "365d"], [null, "All time"]],
    initialDays: 180,
    onChange: (r) => {
      range = r;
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
    let data;
    try {
      data = await api.simultaneous(by, range.since, range.until);
    } catch (err) {
      if (cancelled) return;
      status.textContent = "";
      const e = document.createElement("div");
      e.className = "error-note";
      e.textContent = `Could not load simultaneity: ${err.message}`;
      body.appendChild(e);
      return;
    }
    if (cancelled) return;
    render(data);
  }

  function render(data) {
    // Mirror the upper-triangular cooccurrence list into a full symmetric lookup (see module
    // docstring), and sum each project's own active_days from `buckets` for the diagonal.
    const shared = new Map(); // "a|b" (a<b) -> shared_active_days
    const projectSet = new Set();
    for (const row of data.cooccurrence) {
      const a = row.project_a, b = row.project_b;
      projectSet.add(a);
      projectSet.add(b);
      const key = a < b ? `${a}|${b}` : `${b}|${a}`;
      shared.set(key, row.shared_active_days);
    }

    const ownActiveDays = new Map();
    for (const bucket of data.buckets) {
      for (const p of bucket.projects) {
        projectSet.add(p.project_slug);
        ownActiveDays.set(p.project_slug, (ownActiveDays.get(p.project_slug) || 0) + p.active_days);
      }
    }

    status.textContent = `${projectSet.size} project${projectSet.size === 1 ? "" : "s"} | ${data.cooccurrence.length} overlapping pair${data.cooccurrence.length === 1 ? "" : "s"}`;

    if (projectSet.size === 0) {
      emptyState(body, "No project activity in this window.");
      return;
    }

    const rowKeys = [...projectSet].sort((a, b) => (ownActiveDays.get(b) || 0) - (ownActiveDays.get(a) || 0));

    const getValue = (r, c) => {
      if (r === c) return ownActiveDays.get(r) || 0;
      const key = r < c ? `${r}|${c}` : `${c}|${r}`;
      return shared.get(key) || 0;
    };

    // Color scale is driven by the off-diagonal (true co-occurrence) values so the diagonal's
    // typically-larger "own activity" numbers don't wash out every off-diagonal cell to the
    // same faint step.
    const offDiagMax = Math.max(1, ...[...shared.values()]);

    const { body: chartBody } = chartCard(body, {
      title: `Project co-occurrence, by ${by}`,
      caption: "diagonal = a project's own active days",
      buildTable: () =>
        dataTable(
          [{ key: "project", label: "Project" }, ...rowKeys.map((c) => ({ key: c, label: c, num: true, value: (r) => r[c] }))],
          rowKeys.map((r) => {
            const row = { project: r };
            for (const c of rowKeys) row[c] = getValue(r, c);
            return row;
          })
        ),
    });

    heatmapGrid(chartBody, {
      rowKeys,
      colKeys: rowKeys,
      getValue,
      maxValue: offDiagMax,
      cellClass: (r, c) => (r === c ? "heatmap-cell-diag" : null),
      onRowClick: (r) => navigate("/project/" + encodeURIComponent(r)),
      onColClick: (c) => navigate("/project/" + encodeURIComponent(c)),
      tooltipFor: (r, c, v) =>
        r === c
          ? [{ label: `${r} (own active days)`, value: `${v} day${v === 1 ? "" : "s"}` }]
          : [{ label: `${r} & ${c}`, value: `${v} shared day${v === 1 ? "" : "s"}` }],
    });

    scaleLegend(chartBody, { min: 0, max: offDiagMax, fmt: (v) => `${Math.round(v)}d` });

    const topPairs = [...data.cooccurrence].sort((a, b) => b.shared_active_days - a.shared_active_days).slice(0, 12);
    const heading = document.createElement("div");
    heading.className = "section-heading";
    heading.textContent = "Top overlapping pairs";
    body.appendChild(heading);

    if (topPairs.length === 0) {
      emptyState(body, "No two projects overlapped in this window.");
    } else {
      const table = dataTable(
        [
          {
            key: "project_a",
            label: "Project A",
            render: (td, r) => {
              const a = document.createElement("a");
              a.href = "#/project/" + encodeURIComponent(r.project_a);
              a.textContent = r.project_a;
              td.appendChild(a);
            },
          },
          {
            key: "project_b",
            label: "Project B",
            render: (td, r) => {
              const a = document.createElement("a");
              a.href = "#/project/" + encodeURIComponent(r.project_b);
              a.textContent = r.project_b;
              td.appendChild(a);
            },
          },
          { key: "shared_active_days", label: "Shared active days", num: true },
        ],
        topPairs
      );
      body.appendChild(table);
    }
  }

  // No explicit initial load() call: dateRangeControl's constructor above already fires its
  // onChange synchronously once, triggering the first load() - see timeline.js/spotlight.js
  // for the same pattern and why a second call here would double-render every chart.

  return () => {
    cancelled = true;
  };
}
