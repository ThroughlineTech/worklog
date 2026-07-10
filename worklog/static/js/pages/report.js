// Page 7: Report (ticket 41, Phase 6.11) - pick a date range + one selection axis (a named
// group, a family, a single project, or an ad-hoc multi-select of projects), optionally turn on
// AI narration, and Generate a portfolio report. Generation is a long map-reduce job on the
// server (worklog/web.py's POST /api/report), so this page STARTS a job, POLLS
// GET /api/report/{job_id} on an interval, streams the progress messages as they arrive, and on
// completion renders both the returned markdown AND the deterministic data sections as CHARTS
// (reusing charts.js, so they are theme-aware and token-driven like every other page). The
// markdown can be exported to a .md file matching the reference report format.
//
// Mirrors the structure of pages/timeline.js (the Gantt heatmap + zoom) and pages/simultaneity.js
// (the co-occurrence matrix). Unlike those pages it does NOT auto-load on mount: report
// generation is expensive and explicit (a Generate click), so dateRangeControl's initial
// onChange only seeds the range state - nothing runs until the operator clicks Generate.

import { api } from "../api.js";
import {
  chartCard,
  barChart,
  heatmapGrid,
  scaleLegend,
  dataTable,
  emptyState,
  cssVar,
} from "../charts.js";
import { dateRangeControl, selectControl, buttonGroup } from "../filters.js";
import { hoursFmt, compactNumber, bucketLabel } from "../format.js";
import { renderMarkdown } from "../markdown.js";

export function renderReport(params, query, root) {
  let cancelled = false;
  let pollTimer = null;

  // selection state
  let range = { since: null, until: null };
  let mode = "group"; // group | family | single | adhoc
  let groups = [];
  let projects = [];
  let families = [];
  let narrateOn = false; // default OFF (the epic's hybrid default)
  let selGroup = "";
  let selFamily = "";
  let selSingle = "";
  let adhocEl = null;

  // ------------------------------------------------------------------ shell
  const title = document.createElement("h2");
  title.className = "page-title";
  title.textContent = "Report";
  root.appendChild(title);

  const sub = document.createElement("p");
  sub.className = "page-sub";
  sub.textContent =
    "Generate a portfolio report for a date range and a selection. AI narration is optional (off by default).";
  root.appendChild(sub);

  const filterRow = document.createElement("div");
  filterRow.className = "filter-row";
  root.appendChild(filterRow);

  dateRangeControl(filterRow, {
    presets: [[90, "90d"], [180, "180d"], [365, "365d"], [null, "All time"]],
    initialDays: 180,
    onChange: (r) => {
      range = r;
    },
  });

  buttonGroup(filterRow, {
    labelText: "Select",
    options: [["group", "Group"], ["family", "Family"], ["single", "Project"], ["adhoc", "Ad-hoc"]],
    value: mode,
    onChange: (v) => {
      mode = v;
      renderPicker();
    },
  });

  const pickerSlot = document.createElement("div");
  pickerSlot.className = "report-picker";
  filterRow.appendChild(pickerSlot);

  const narrateLabel = document.createElement("label");
  const narrateCb = document.createElement("input");
  narrateCb.type = "checkbox";
  narrateCb.checked = narrateOn;
  narrateCb.addEventListener("change", () => {
    narrateOn = narrateCb.checked;
  });
  narrateLabel.append(narrateCb, " AI narrative");
  filterRow.appendChild(narrateLabel);

  const genBtn = document.createElement("button");
  genBtn.type = "button";
  genBtn.className = "table-toggle report-generate";
  genBtn.textContent = "Generate";
  genBtn.addEventListener("click", onGenerate);
  filterRow.appendChild(genBtn);

  const spacer = document.createElement("div");
  spacer.className = "spacer";
  filterRow.appendChild(spacer);

  const status = document.createElement("span");
  status.className = "filter-status";
  filterRow.appendChild(status);

  const errorSlot = document.createElement("div");
  root.appendChild(errorSlot);

  const progressBox = document.createElement("div");
  root.appendChild(progressBox);

  const results = document.createElement("div");
  root.appendChild(results);

  loadPickerData();

  // ------------------------------------------------------------------ picker data + rendering

  async function loadPickerData() {
    pickerSlot.textContent = "";
    const loading = noteEl("Loading selection lists...");
    pickerSlot.appendChild(loading);
    let g, p;
    try {
      [g, p] = await Promise.all([api.groups(), api.projects()]);
    } catch (err) {
      if (cancelled) return;
      pickerSlot.textContent = "";
      showError(`Could not load selection lists: ${err.message}`);
      genBtn.disabled = true;
      return;
    }
    if (cancelled) return;
    groups = g || [];
    projects = p || [];
    families = [...new Set(projects.map((x) => x.family).filter(Boolean))].sort();
    selGroup = groups.length ? groups[0].group_slug : "";
    selFamily = families.length ? families[0] : "";
    selSingle = projects.length ? projects[0].project_slug : "";
    renderPicker();
  }

  function projectLabel(p) {
    return p.display_name ? `${p.display_name} (${p.project_slug})` : p.project_slug;
  }

  function renderPicker() {
    pickerSlot.textContent = "";
    adhocEl = null;
    if (mode === "group") {
      if (!groups.length) return void pickerSlot.appendChild(noteEl("No groups defined."));
      selectControl(pickerSlot, {
        labelText: "Group",
        options: groups.map((x) => [x.group_slug, `${x.group_slug} (${x.members.length})`]),
        value: selGroup,
        onChange: (v) => {
          selGroup = v;
        },
      });
    } else if (mode === "family") {
      if (!families.length) return void pickerSlot.appendChild(noteEl("No families defined."));
      selectControl(pickerSlot, {
        labelText: "Family",
        options: families.map((f) => [f, f]),
        value: selFamily,
        onChange: (v) => {
          selFamily = v;
        },
      });
    } else if (mode === "single") {
      if (!projects.length) return void pickerSlot.appendChild(noteEl("No projects."));
      selectControl(pickerSlot, {
        labelText: "Project",
        options: projects.map((p) => [p.project_slug, projectLabel(p)]),
        value: selSingle,
        onChange: (v) => {
          selSingle = v;
        },
      });
    } else {
      // ad-hoc multi-select (native multi-<select>)
      if (!projects.length) return void pickerSlot.appendChild(noteEl("No projects."));
      const label = document.createElement("label");
      label.textContent = "Projects";
      adhocEl = document.createElement("select");
      adhocEl.multiple = true;
      adhocEl.size = Math.min(8, Math.max(3, projects.length));
      adhocEl.className = "report-adhoc";
      for (const p of projects) {
        const opt = document.createElement("option");
        opt.value = p.project_slug;
        opt.textContent = projectLabel(p);
        adhocEl.appendChild(opt);
      }
      label.appendChild(adhocEl);
      pickerSlot.appendChild(label);
    }
  }

  function currentAxis() {
    if (mode === "group") {
      if (!selGroup) return { ok: false, message: "No group selected." };
      return { ok: true, params: { group: selGroup } };
    }
    if (mode === "family") {
      if (!selFamily) return { ok: false, message: "No family selected." };
      return { ok: true, params: { family: selFamily } };
    }
    if (mode === "single") {
      if (!selSingle) return { ok: false, message: "No project selected." };
      return { ok: true, params: { projects: selSingle } };
    }
    const chosen = adhocEl ? [...adhocEl.selectedOptions].map((o) => o.value) : [];
    if (!chosen.length) return { ok: false, message: "Select at least one project." };
    return { ok: true, params: { projects: chosen.join(",") } };
  }

  // ------------------------------------------------------------------ generate + poll

  async function onGenerate() {
    const axis = currentAxis();
    if (!axis.ok) {
      showError(axis.message);
      return;
    }
    stopPolling();
    showError("");
    results.textContent = "";
    progressBox.textContent = "";
    setBusy(true);

    let started;
    try {
      started = await api.startReport({
        since: range.since,
        until: range.until,
        narrate: narrateOn,
        ...axis.params,
      });
    } catch (err) {
      if (cancelled) return;
      setBusy(false);
      showError(`Could not start report: ${err.message}`);
      return;
    }
    if (cancelled) return;
    renderProgress(["Report job started..."]);
    startPolling(started.job_id);
  }

  function startPolling(jobId) {
    stopPolling();
    let inFlight = false;
    async function poll() {
      if (inFlight || cancelled) return;
      inFlight = true;
      let body;
      try {
        body = await api.reportStatus(jobId);
      } catch (err) {
        inFlight = false;
        if (cancelled) return;
        stopPolling();
        setBusy(false);
        progressBox.textContent = "";
        showError(`Report polling failed: ${err.message}`);
        return;
      }
      inFlight = false;
      if (cancelled) return;
      renderProgress(body.progress || []);
      if (body.status === "running") return;
      stopPolling();
      setBusy(false);
      progressBox.textContent = "";
      if (body.status === "error") {
        showError(body.detail || "Report generation failed.");
      } else if (body.status === "done") {
        renderResult(body.result);
      }
    }
    poll(); // immediate first poll, then interval (cleared by cleanup/stopPolling)
    pollTimer = setInterval(poll, 1000);
  }

  function stopPolling() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function renderProgress(messages) {
    progressBox.textContent = "";
    const head = document.createElement("div");
    head.className = "loading-note";
    head.textContent = "Generating report...";
    progressBox.appendChild(head);
    if (messages && messages.length) {
      const ul = document.createElement("ul");
      ul.className = "report-progress";
      for (const m of messages) {
        const li = document.createElement("li");
        li.textContent = m;
        ul.appendChild(li);
      }
      progressBox.appendChild(ul);
    }
  }

  // ------------------------------------------------------------------ result rendering

  function renderResult(result) {
    results.textContent = "";
    if (!result) {
      emptyState(results, "No report produced.");
      return;
    }
    const data = result.data || {};
    const hoursBundle = data.hours || {};

    renderHeadline(results, data.headline || {});
    renderExport(results, result.markdown || "");
    renderMonthlyHoursChart(results, hoursBundle.by_month || []);
    renderHoursHeatmap(results, hoursBundle.rows || []);
    renderTimelineSection(results, data.timeline || []);
    renderCooccurrence(results, data.cooccurrence || [], data.timeline || []);

    if (result.narrated === false) {
      const note = document.createElement("div");
      note.className = "narration-panel narration-unavailable";
      note.textContent = "Deterministic-only report (AI narration off or unavailable).";
      results.appendChild(note);
    }

    const mdHeading = document.createElement("div");
    mdHeading.className = "section-heading";
    mdHeading.textContent = "Report";
    results.appendChild(mdHeading);

    const mdCard = document.createElement("div");
    mdCard.className = "chart-card report-markdown";
    mdCard.appendChild(renderMarkdown(result.markdown || ""));
    results.appendChild(mdCard);
  }

  function renderHeadline(container, headline) {
    const card = document.createElement("div");
    card.className = "stat-card report-headline";
    const row = document.createElement("div");
    row.className = "stat-row";
    const figs = [
      ["Hours", hoursFmt(headline.hours || 0)],
      ["Commits", compactNumber(headline.commits || 0)],
      ["Active days", String(headline.active_days || 0)],
    ];
    for (const [label, value] of figs) {
      const fig = document.createElement("div");
      fig.className = "stat-figure";
      const v = document.createElement("span");
      v.className = "value";
      v.textContent = value;
      const l = document.createElement("span");
      l.className = "label";
      l.textContent = label;
      fig.append(v, l);
      row.appendChild(fig);
    }
    card.appendChild(row);
    container.appendChild(card);
  }

  function renderExport(container, markdown) {
    const bar = document.createElement("div");
    bar.className = "report-actions";

    const dl = document.createElement("button");
    dl.type = "button";
    dl.className = "table-toggle";
    dl.textContent = "Download .md";
    dl.addEventListener("click", () => {
      const blob = new Blob([markdown], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "worklog-report.md";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    });
    bar.appendChild(dl);

    const pr = document.createElement("button");
    pr.type = "button";
    pr.className = "table-toggle";
    pr.textContent = "Print";
    pr.addEventListener("click", () => window.print());
    bar.appendChild(pr);

    container.appendChild(bar);
  }

  function renderMonthlyHoursChart(container, byMonth) {
    const { body } = chartCard(container, {
      title: "Hours by month",
      caption: "estimated effort per month",
      buildTable: () =>
        dataTable(
          [
            { key: "month", label: "Month" },
            { key: "hours", label: "Hours", num: true, value: (r) => hoursFmt(r.hours) },
          ],
          byMonth
        ),
    });
    if (!byMonth.length) {
      emptyState(body, "No hours in this window.");
      return;
    }
    barChart(body, {
      categories: byMonth.map((m) => m.month),
      series: [
        {
          label: "Hours",
          color: cssVar("--series-1"),
          values: byMonth.map((m) => ({ label: m.month, value: m.hours || 0 })),
        },
      ],
      valueFmt: hoursFmt,
    });
  }

  function renderHoursHeatmap(container, rows) {
    const monthsSet = new Set();
    const projTotals = new Map();
    const cell = new Map();
    for (const r of rows) {
      monthsSet.add(r.month);
      const key = r.project_slug + "|" + r.month;
      cell.set(key, (cell.get(key) || 0) + (r.hours || 0));
      projTotals.set(r.project_slug, (projTotals.get(r.project_slug) || 0) + (r.hours || 0));
    }
    const colKeys = [...monthsSet].sort();
    const rowKeys = [...projTotals.keys()].sort((a, b) => projTotals.get(b) - projTotals.get(a));
    const getValue = (r, c) => cell.get(r + "|" + c) || 0;
    const maxValue = Math.max(1, ...[...cell.values()]);

    const { body } = chartCard(container, {
      title: "Hours by project and month",
      caption: "cell = estimated hours",
      buildTable: () =>
        dataTable(
          [
            { key: "project", label: "Project" },
            ...colKeys.map((c) => ({ key: c, label: c, num: true, value: (r) => hoursFmt(r[c]) })),
          ],
          rowKeys.map((r) => {
            const o = { project: r };
            for (const c of colKeys) o[c] = getValue(r, c);
            return o;
          })
        ),
    });
    if (!rowKeys.length || !colKeys.length) {
      emptyState(body, "No hours in this window.");
      return;
    }
    heatmapGrid(body, {
      rowKeys,
      colKeys,
      getValue,
      maxValue,
      tooltipFor: (r, c, v) => [{ label: `${r} / ${c}`, value: hoursFmt(v || 0) }],
    });
    scaleLegend(body, { min: 0, max: maxValue, fmt: (v) => hoursFmt(v) });
  }

  function renderTimelineSection(container, timelineRows) {
    const heading = document.createElement("div");
    heading.className = "section-heading";
    heading.textContent = "Activity timeline";
    container.appendChild(heading);

    const controls = document.createElement("div");
    controls.className = "filter-row";
    container.appendChild(controls);

    const cardWrap = document.createElement("div");
    container.appendChild(cardWrap);

    let by = "month";
    function draw() {
      cardWrap.textContent = "";
      renderTimelineChart(cardWrap, timelineRows, by);
    }
    buttonGroup(controls, {
      labelText: "Zoom",
      options: [["day", "Day"], ["week", "Week"], ["month", "Month"]],
      value: by,
      onChange: (v) => {
        by = v;
        draw();
      },
    });
    draw();
  }

  function renderTimelineChart(container, dayRows, by) {
    const perCell = new Map();
    const projTotals = new Map();
    const colSet = new Set();
    for (const row of dayRows) {
      const label = bucketLabel(row.bucket, by);
      colSet.add(label);
      const key = row.project_slug + "|" + label;
      perCell.set(key, (perCell.get(key) || 0) + (row.commits || 0));
      projTotals.set(row.project_slug, (projTotals.get(row.project_slug) || 0) + (row.commits || 0));
    }
    const colKeys = [...colSet].sort();
    const rowKeys = [...projTotals.keys()].sort((a, b) => projTotals.get(b) - projTotals.get(a));
    const getValue = (r, c) => perCell.get(r + "|" + c) || 0;
    const maxValue = Math.max(1, ...[...perCell.values()]);

    const { body } = chartCard(container, {
      title: `Commits per project, by ${by}`,
      caption: "cell = commits in that bucket",
      buildTable: () =>
        dataTable(
          [
            { key: "project", label: "Project" },
            ...colKeys.map((c) => ({ key: c, label: c, num: true, value: (r) => r[c] || 0 })),
          ],
          rowKeys.map((r) => {
            const o = { project: r };
            for (const c of colKeys) o[c] = getValue(r, c);
            return o;
          })
        ),
    });
    if (!rowKeys.length || !colKeys.length) {
      emptyState(body, "No commit activity in this window.");
      return;
    }
    heatmapGrid(body, {
      rowKeys,
      colKeys,
      getValue,
      maxValue,
      tooltipFor: (r, c, v) => [
        { label: `${r} - ${c}`, value: `${v || 0} commit${v === 1 ? "" : "s"}` },
      ],
    });
    scaleLegend(body, { min: 0, max: maxValue, fmt: (v) => `${Math.round(v)}` });
  }

  function renderCooccurrence(container, cooccurrence, timelineRows) {
    const heading = document.createElement("div");
    heading.className = "section-heading";
    heading.textContent = "Co-occurrence";
    container.appendChild(heading);

    const card = document.createElement("div");
    container.appendChild(card);

    // Mirror pages/simultaneity.js: the API returns an UPPER-TRIANGULAR pair list; mirror it into
    // a symmetric lookup and fill the diagonal with each project's own active days. The report
    // slice has no `buckets`, so own-active-days is derived from the timeline (distinct day
    // buckets per project) instead.
    const shared = new Map();
    const projectSet = new Set();
    for (const row of cooccurrence) {
      projectSet.add(row.project_a);
      projectSet.add(row.project_b);
      const a = row.project_a;
      const b = row.project_b;
      const key = a < b ? `${a}|${b}` : `${b}|${a}`;
      shared.set(key, row.shared_active_days);
    }
    const ownDays = new Map();
    const seen = new Set();
    for (const r of timelineRows) {
      projectSet.add(r.project_slug);
      const k = r.project_slug + "|" + r.bucket;
      if (!seen.has(k)) {
        seen.add(k);
        ownDays.set(r.project_slug, (ownDays.get(r.project_slug) || 0) + 1);
      }
    }

    if (projectSet.size === 0) {
      emptyState(card, "No project activity in this window.");
      return;
    }

    const rowKeys = [...projectSet].sort((a, b) => (ownDays.get(b) || 0) - (ownDays.get(a) || 0));
    const getValue = (r, c) => {
      if (r === c) return ownDays.get(r) || 0;
      const key = r < c ? `${r}|${c}` : `${c}|${r}`;
      return shared.get(key) || 0;
    };
    const offDiagMax = Math.max(1, ...[...shared.values()]);

    const { body } = chartCard(card, {
      title: "Project co-occurrence",
      caption: "diagonal = a project's own active days",
      buildTable: () =>
        dataTable(
          [
            { key: "project", label: "Project" },
            ...rowKeys.map((c) => ({ key: c, label: c, num: true, value: (r) => r[c] })),
          ],
          rowKeys.map((r) => {
            const o = { project: r };
            for (const c of rowKeys) o[c] = getValue(r, c);
            return o;
          })
        ),
    });
    heatmapGrid(body, {
      rowKeys,
      colKeys: rowKeys,
      getValue,
      maxValue: offDiagMax,
      cellClass: (r, c) => (r === c ? "heatmap-cell-diag" : null),
      tooltipFor: (r, c, v) =>
        r === c
          ? [{ label: `${r} (own active days)`, value: `${v} day${v === 1 ? "" : "s"}` }]
          : [{ label: `${r} & ${c}`, value: `${v} shared day${v === 1 ? "" : "s"}` }],
    });
    scaleLegend(body, { min: 0, max: offDiagMax, fmt: (v) => `${Math.round(v)}d` });
  }

  // ------------------------------------------------------------------ small helpers

  function setBusy(b) {
    genBtn.disabled = b;
    status.textContent = b ? "Generating..." : "";
  }

  function showError(msg) {
    errorSlot.textContent = "";
    if (!msg) return;
    const e = document.createElement("div");
    e.className = "error-note";
    e.textContent = msg;
    errorSlot.appendChild(e);
  }

  function noteEl(text) {
    const span = document.createElement("span");
    span.className = "hint";
    span.textContent = text;
    return span;
  }

  // Cleanup: cancel any in-flight poll interval so navigating away stops polling (the router
  // calls this before mounting the next page).
  return () => {
    cancelled = true;
    stopPolling();
  };
}
