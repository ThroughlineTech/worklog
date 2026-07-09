// Page 5: Query bar - free text + date range across commits and tickets (docs/WORKFLOW.md
// Section 7). Data source: GET /api/search?q= -> {commits[], tickets[]}.
//
// JUDGMENT CALL - date range: worklog/query.py's search(conn, text) takes ONLY a text
// argument; there is no since/until parameter (confirmed by reading its signature and SQL -
// it has no date predicate at all). Per this ticket's brief ("prefer client-side filtering...
// do not invent server-side params that don't exist"), the date range here is applied
// client-side after the fetch:
//   - commits carry `authored_date_local` (YYYY-MM-DD) on every row - filtered directly.
//   - tickets from search() carry ONLY `completed_utc` (nullable) - id, identifier, title,
//     state, project_slug, url, completed_utc is the full row shape; created_utc/updated_utc
//     are NOT included even though the underlying SQL orders by updated_utc. This is a real
//     gap: an open ticket (completed_utc IS NULL) has no date field to filter on at all. Rather
//     than silently dropping every open ticket whenever a date range is set (which would look
//     like "no open tickets ever match a search"), a ticket with no completed_utc is KEPT
//     regardless of the selected range, and a hint below the ticket table says so explicitly.
//     Extending search() to accept since/until (or return created_utc) would fix this properly,
//     but that is worklog/query.py - ticket 20's territory - not this ticket's scope.

import { api } from "../api.js";
import { dataTable, emptyState } from "../charts.js";
import { dateRangeControl, textControl } from "../filters.js";
import { fmtDate } from "../format.js";

export function renderQuery(params, query, root) {
  let cancelled = false;
  let q = query.q || "";
  let range = { since: null, until: null };
  let requestId = 0;

  const title = document.createElement("h2");
  title.className = "page-title";
  title.textContent = "Query";
  root.appendChild(title);

  const sub = document.createElement("p");
  sub.className = "page-sub";
  sub.textContent = "Free text search across commit subjects and Plane ticket titles.";
  root.appendChild(sub);

  const filterRow = document.createElement("div");
  filterRow.className = "filter-row";
  root.appendChild(filterRow);

  const status = document.createElement("span");
  status.className = "filter-status";

  const body = document.createElement("div");
  root.appendChild(body);

  textControl(filterRow, {
    labelText: "Search",
    value: q,
    placeholder: "e.g. hours model",
    debounceMs: 300,
    onChange: (v) => {
      q = v;
      load();
    },
  });

  dateRangeControl(filterRow, {
    presets: [[30, "30d"], [90, "90d"], [365, "365d"], [null, "All time"]],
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
    if (!q || !q.trim()) {
      status.textContent = "";
      body.textContent = "";
      emptyState(body, "Type a search term above to search commits and tickets.");
      return;
    }
    const myRequest = ++requestId;
    status.textContent = "Searching...";
    let data;
    try {
      data = await api.search(q.trim());
    } catch (err) {
      if (cancelled || myRequest !== requestId) return;
      status.textContent = "";
      body.textContent = "";
      const e = document.createElement("div");
      e.className = "error-note";
      e.textContent = `Search failed: ${err.message}`;
      body.appendChild(e);
      return;
    }
    if (cancelled || myRequest !== requestId) return;
    render(data);
  }

  function inRange(dateStr) {
    if (!dateStr) return true;
    if (range.since && dateStr < range.since) return false;
    if (range.until && dateStr.slice(0, 10) > range.until) return false;
    return true;
  }

  function render(data) {
    body.textContent = "";

    const commits = data.commits.filter((c) => inRange(c.authored_date_local));
    // Tickets: filter by completed_utc when present; keep undated (open) tickets regardless of
    // range - see the module docstring's judgment-call note.
    const tickets = data.tickets.filter((t) => !t.completed_utc || inRange(t.completed_utc.slice(0, 10)));

    status.textContent = `${commits.length} commit${commits.length === 1 ? "" : "s"}, ${tickets.length} ticket${tickets.length === 1 ? "" : "s"}`;

    const commitsHeading = document.createElement("div");
    commitsHeading.className = "section-heading";
    commitsHeading.textContent = `Commits (${commits.length})`;
    body.appendChild(commitsHeading);

    if (commits.length === 0) {
      emptyState(body, "No matching commits.");
    } else {
      body.appendChild(
        dataTable(
          [
            { key: "authored_date_local", label: "Date" },
            {
              key: "project_slug",
              label: "Project",
              render: (td, r) => {
                if (!r.project_slug) {
                  td.textContent = "-";
                  return;
                }
                const a = document.createElement("a");
                a.href = "#/project/" + encodeURIComponent(r.project_slug);
                a.textContent = r.project_slug;
                td.appendChild(a);
              },
            },
            { key: "subject", label: "Subject" },
            { key: "sha", label: "SHA", value: (r) => (r.sha || "").slice(0, 8) },
          ],
          commits
        )
      );
    }

    const ticketsHeading = document.createElement("div");
    ticketsHeading.className = "section-heading";
    ticketsHeading.textContent = `Tickets (${tickets.length})`;
    body.appendChild(ticketsHeading);

    if (tickets.length === 0) {
      emptyState(body, "No matching tickets.");
    } else {
      body.appendChild(
        dataTable(
          [
            { key: "identifier", label: "ID" },
            {
              key: "project_slug",
              label: "Project",
              render: (td, r) => {
                if (!r.project_slug) {
                  td.textContent = "-";
                  return;
                }
                const a = document.createElement("a");
                a.href = "#/project/" + encodeURIComponent(r.project_slug);
                a.textContent = r.project_slug;
                td.appendChild(a);
              },
            },
            { key: "title", label: "Title" },
            { key: "state", label: "State" },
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
          tickets
        )
      );
      if (range.since || range.until) {
        const hint = document.createElement("p");
        hint.className = "hint";
        hint.textContent = "Note: open tickets have no completion date to filter on, so they are shown regardless of the selected range (search() has no created/updated date field - see this page's source comment).";
        body.appendChild(hint);
      }
    }
  }

  // No explicit initial load() call: dateRangeControl's constructor above already fires its
  // onChange synchronously once, triggering the first load() (a no-op empty-state render here
  // since `q` starts empty, unless a `?q=` deep link was in the URL). See timeline.js for why
  // an extra call here would double up.

  return () => {
    cancelled = true;
  };
}
