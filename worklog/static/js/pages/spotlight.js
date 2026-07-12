// Page 3: Project spotlight - one project's full history: per-bucket activity + churn +
// hours, its Plane tickets, stack, machines-seen (docs/WORKFLOW.md Section 7). Data source:
// GET /api/project/{slug}?by=&since=&until=.
//
// Commits and churn are two measures on different scales, so per dataviz anti-patterns.md
// ("dual-axis charts") they get two separate single-axis bar charts rather than one chart
// with two y-scales. `hours` is only populated when by='month' (worklog/query.py's project()
// docstring: day/week buckets carry hours=None - "there is no well-defined sub-month hours
// split") so the hours chart only renders in month view.

import { api } from "../api.js";
import { chartCard, barChart, dataTable, emptyState, cssVar } from "../charts.js";
import { buttonGroup, dateRangeControl } from "../filters.js";
import { hoursFmt, fmtDate, compactNumber } from "../format.js";
import { renderMarkdown } from "../markdown.js";

// Short "what the profile could NOT be built from" line, from a project_profiles coverage dict
// (ticket 52, 7.4). Empty string when coverage is absent or complete, so the caller renders no note.
function profileCoverageNote(coverage) {
  if (!coverage) return "";
  const missing = [];
  if (!coverage.readme_found) missing.push("README");
  if (!coverage.commit_bodies) missing.push("commit message bodies");
  if (!coverage.manifests_found || coverage.manifests_found.length === 0)
    missing.push("dependency manifests");
  if (coverage.file_source === "none") missing.push("file snapshots");
  if (missing.length === 0) return "";
  return "Profile built without " + missing.join(", ") + ".";
}

export function renderSpotlight(params, query, root) {
  let cancelled = false;
  const slug = params.slug;
  let by = query.by || "week";
  let range = { since: null, until: null };

  const title = document.createElement("h2");
  title.className = "page-title";
  title.textContent = slug;
  root.appendChild(title);

  const sub = document.createElement("p");
  sub.className = "page-sub";
  sub.textContent = "Full history for this project.";
  root.appendChild(sub);

  // Baseline project profile (ticket 52, 7.4). WINDOW-INDEPENDENT, so it is fetched ONCE here,
  // right after the subtitle and OUTSIDE render() (which is re-run on every bucket/date filter
  // change and clears `body`, not this box). Renders nothing when the project has no profile yet
  // or the fetch fails - it must never break the page.
  const profileBox = document.createElement("div");
  profileBox.className = "project-profile";
  root.appendChild(profileBox);
  (async () => {
    let profile;
    try {
      profile = await api.projectProfile(slug);
    } catch (_) {
      return;
    }
    if (cancelled || !profile || !profile.profile_md) return;
    const heading = document.createElement("div");
    heading.className = "section-heading";
    heading.textContent = "Baseline profile";
    profileBox.appendChild(heading);
    profileBox.appendChild(renderMarkdown(profile.profile_md));
    const note = profileCoverageNote(profile.coverage);
    if (note) {
      const p = document.createElement("p");
      p.className = "page-sub";
      p.textContent = note;
      profileBox.appendChild(p);
    }
  })();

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
    initialDays: null,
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
      data = await api.project(slug, by, range.since, range.until);
    } catch (err) {
      if (cancelled) return;
      status.textContent = "";
      const e = document.createElement("div");
      e.className = "error-note";
      e.textContent = `Could not load ${slug}: ${err.message}`;
      body.appendChild(e);
      return;
    }
    if (cancelled) return;
    render(data);
  }

  function render(data) {
    status.textContent = `${data.buckets.length} bucket${data.buckets.length === 1 ? "" : "s"}`;

    if (data.machines && data.machines.length) {
      const machHeading = document.createElement("div");
      machHeading.className = "section-heading";
      machHeading.textContent = "Machines seen";
      body.appendChild(machHeading);
      const badges = document.createElement("div");
      badges.className = "machine-badges";
      for (const m of data.machines) {
        const b = document.createElement("span");
        b.className = "badge";
        b.textContent = m;
        badges.appendChild(b);
      }
      body.appendChild(badges);
    }

    if (data.buckets.length === 0) {
      emptyState(body, "No commit activity in this window.");
    } else {
      const accent = cssVar("--series-1");
      const categories = data.buckets.map((b) => b.bucket);

      const { body: commitsBody } = chartCard(body, {
        title: `Commits per ${data.by}`,
        buildTable: () =>
          dataTable(
            [
              { key: "bucket", label: "Bucket" },
              { key: "commits", label: "Commits", num: true },
              { key: "churn", label: "Churn", num: true },
              { key: "active_days", label: "Active days", num: true },
              { key: "hours", label: "Hours", num: true, value: (r) => (r.hours === null || r.hours === undefined ? "-" : Math.round(r.hours * 10) / 10) },
            ],
            data.buckets
          ),
      });
      barChart(commitsBody, {
        categories,
        series: [{ label: "Commits", color: accent, values: data.buckets.map((b) => ({ label: b.bucket, value: b.commits })) }],
        valueFmt: (v) => `${v} commit${v === 1 ? "" : "s"}`,
      });

      const { body: churnBody } = chartCard(body, {
        title: `Churn per ${data.by}`,
        caption: "insertions + deletions",
        buildTable: () =>
          dataTable(
            [
              { key: "bucket", label: "Bucket" },
              { key: "churn", label: "Churn", num: true },
            ],
            data.buckets
          ),
      });
      const churnColor = cssVar("--series-2");
      barChart(churnBody, {
        categories,
        series: [{ label: "Churn", color: churnColor, values: data.buckets.map((b) => ({ label: b.bucket, value: b.churn })) }],
        valueFmt: (v) => `${compactNumber(v)} lines`,
      });

      if (data.by === "month") {
        const hoursBuckets = data.buckets.filter((b) => b.hours !== null && b.hours !== undefined);
        if (hoursBuckets.length) {
          const { body: hoursBody } = chartCard(body, {
            title: "Hours per month",
            buildTable: () =>
              dataTable(
                [
                  { key: "bucket", label: "Month" },
                  { key: "hours", label: "Hours", num: true, value: (r) => Math.round(r.hours * 10) / 10 },
                ],
                hoursBuckets
              ),
          });
          const hoursColor = cssVar("--series-5");
          barChart(hoursBody, {
            categories: hoursBuckets.map((b) => b.bucket),
            series: [{ label: "Hours", color: hoursColor, values: hoursBuckets.map((b) => ({ label: b.bucket, value: b.hours })) }],
            valueFmt: (v) => hoursFmt(v),
          });
        }
      }
    }

    const ticketsHeading = document.createElement("div");
    ticketsHeading.className = "section-heading";
    ticketsHeading.textContent = `Plane tickets (${data.tickets.length})`;
    body.appendChild(ticketsHeading);

    if (data.tickets.length === 0) {
      emptyState(body, "No Plane tickets for this project.");
    } else {
      const table = dataTable(
        [
          { key: "identifier", label: "ID" },
          { key: "title", label: "Title" },
          { key: "state", label: "State" },
          { key: "priority", label: "Priority" },
          { key: "assignee", label: "Assignee" },
          { key: "completed_utc", label: "Completed", value: (r) => fmtDate(r.completed_utc) },
          {
            key: "url",
            label: "Link",
            render: (td, r) => {
              if (!r.url) {
                td.textContent = "-";
                return;
              }
              const a = document.createElement("a");
              a.href = r.url;
              a.target = "_blank";
              a.rel = "noopener";
              a.textContent = "Open";
              td.appendChild(a);
            },
          },
        ],
        data.tickets
      );
      body.appendChild(table);
    }
  }

  // No explicit initial load() call here: dateRangeControl's constructor above already fires
  // its onChange synchronously once (applying the initial preset), which triggers the first
  // load(). Calling load() again here would race a second, redundant fetch against the first
  // and (since render() only appends) end up rendering every chart twice - caught by a real
  // concurrent-request browser smoke test (ticket 21), not by static reading.

  return () => {
    cancelled = true;
  };
}
