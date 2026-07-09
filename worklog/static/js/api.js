// Thin fetch wrappers over worklog/web.py's JSON API (docs/WORKFLOW.md Section 7). Every
// function here maps 1:1 to a route in worklog/web.py - see that module's docstring for exact
// field shapes (it defers to worklog/query.py's per-function docstrings). No caching, no
// retries: this is a low-traffic single-operator tool, callers debounce where it matters
// (the query bar).

const BASE = ""; // same-origin: the SPA is served by the same FastAPI app at "/"

class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `request failed (${status})`);
    this.status = status;
    this.detail = detail;
  }
}

async function getJSON(path, params) {
  const url = new URL(path, window.location.origin + BASE + "/");
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, v);
    }
  }
  const resp = await fetch(url.pathname + url.search, { headers: { Accept: "application/json" } });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = await resp.json();
      detail = body.detail || detail;
    } catch (_) {
      /* non-JSON error body - keep statusText */
    }
    throw new ApiError(resp.status, detail);
  }
  return resp.json();
}

export const api = {
  // GET /api/recent?days=&author= -> list[{project_slug, active_days, commits, churn,
  //   top_subjects[], open_tickets}]
  recent(days = 14, author = "dan") {
    return getJSON("/api/recent", { days, author });
  },

  // GET /api/project/{slug}?by=&since=&until= -> {project_slug, by, buckets[], tickets[], machines[]}
  project(slug, by = "week", since = null, until = null) {
    return getJSON(`/api/project/${encodeURIComponent(slug)}`, { by, since, until });
  },

  // GET /api/simultaneous?by=&since=&until= -> {by, buckets[], cooccurrence[]}
  simultaneous(by = "week", since = null, until = null) {
    return getJSON("/api/simultaneous", { by, since, until });
  },

  // GET /api/hours?by=&project= -> list[dict] (shape depends on `by`, see query.py)
  hours(by = "month", project = null) {
    return getJSON("/api/hours", { by, project });
  },

  // GET /api/timeline?since=&until= -> list[{project_slug, bucket, commits, churn}] (day granularity)
  timeline(since = null, until = null) {
    return getJSON("/api/timeline", { since, until });
  },

  // GET /api/search?q= -> {commits[], tickets[]}
  search(q) {
    return getJSON("/api/search", { q });
  },
};

export { ApiError };
