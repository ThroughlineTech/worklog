// Thin fetch wrappers over worklog/web.py's JSON API (docs/WORKFLOW.md Section 7). Every
// function here maps 1:1 to a route in worklog/web.py - see that module's docstring for exact
// field shapes (it defers to worklog/query.py's per-function docstrings). No caching, no
// retries: this is a low-traffic single-operator tool, callers debounce where it matters
// (the query bar).
//
// AUTH (ticket 27, Phase 4.4): every route below now sits behind worklog/web.py's
// AuthMiddleware. A 401 means "no/expired session" - handled in ONE place here
// (redirectToLogin, called from both getJSON and postJSON) rather than in every page, which is
// the "clean way to detect not logged in" the ticket asks for: a page's own try/catch around
// api.recent()/api.search()/etc. never needs to special-case 401, since the browser navigates
// away to /login.html before the caller's .catch() would even see the rejected promise resolve
// (the redirect assignment happens synchronously in the same tick the 401 is detected).

const BASE = ""; // same-origin: the SPA is served by the same FastAPI app at "/"

class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `request failed (${status})`);
    this.status = status;
    this.detail = detail;
  }
}

function redirectToLogin() {
  const here = window.location.pathname + window.location.search + window.location.hash;
  window.location.href = "/login.html?next=" + encodeURIComponent(here);
}

async function parseErrorDetail(resp) {
  let detail = resp.statusText;
  try {
    const body = await resp.json();
    detail = body.detail || detail;
  } catch (_) {
    /* non-JSON error body - keep statusText */
  }
  return detail;
}

async function getJSON(path, params) {
  const url = new URL(path, window.location.origin + BASE + "/");
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, v);
    }
  }
  const resp = await fetch(url.pathname + url.search, { headers: { Accept: "application/json" } });
  if (resp.status === 401) {
    redirectToLogin();
    throw new ApiError(401, "not authenticated");
  }
  if (!resp.ok) {
    throw new ApiError(resp.status, await parseErrorDetail(resp));
  }
  return resp.json();
}

// POST helper for the auth routes below. Deliberately NOT auto-redirecting on 401 the way
// getJSON does - a 401 from POST /api/login means "wrong password" (stay on the login form and
// show the message), not "session expired, bounce to the login page you are already on"; a 401
// from POST /api/admin/password (which cannot happen once past AuthMiddleware, since that route
// is itself gated - but see api.js callers) is handled by the caller too. Callers that DO want
// the redirect-on-401 behavior (none currently - logout/changePassword are only ever called
// from an already-authenticated page) can check `err.status === 401` themselves.
async function postJSON(path, body) {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body || {}),
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, await parseErrorDetail(resp));
  }
  return resp.json();
}

// POST with params carried as a QUERY string (not a JSON body) - the /api/report endpoint reads
// query params, matching the CLI/other trigger routes. Redirects on 401 exactly like getJSON,
// since (unlike postJSON's login/logout callers) these are only ever called from an
// already-authenticated SPA page where a 401 means "session expired, bounce to login". Returns
// the parsed JSON, or throws ApiError on any other non-2xx.
async function postForm(path, params) {
  const url = new URL(path, window.location.origin + BASE + "/");
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, v);
    }
  }
  const resp = await fetch(url.pathname + url.search, {
    method: "POST",
    headers: { Accept: "application/json" },
  });
  if (resp.status === 401) {
    redirectToLogin();
    throw new ApiError(401, "not authenticated");
  }
  if (!resp.ok) {
    throw new ApiError(resp.status, await parseErrorDetail(resp));
  }
  return resp.json();
}

// PUT with a JSON body (the origin-seed writer). Redirects on 401 like getJSON/postForm, since it
// is only ever called from an already-authenticated SPA page where a 401 means "session expired".
async function putJSON(path, body) {
  const resp = await fetch(path, {
    method: "PUT",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body || {}),
  });
  if (resp.status === 401) {
    redirectToLogin();
    throw new ApiError(401, "not authenticated");
  }
  if (!resp.ok) {
    throw new ApiError(resp.status, await parseErrorDetail(resp));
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

  // GET /api/project/{slug}/profile -> {profile_md, coverage, generated_utc} | null (ticket 52).
  // null = no baseline profile generated yet; the Spotlight page then renders nothing.
  projectProfile(slug) {
    return getJSON(`/api/project/${encodeURIComponent(slug)}/profile`);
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

  // GET /api/groups -> list[{group_slug, members[]}] (ticket 41 report pickers)
  groups() {
    return getJSON("/api/groups");
  },

  // GET /api/projects -> list[{project_slug, display_name, family, domain, status}] (ticket 41)
  projects() {
    return getJSON("/api/projects");
  },

  // POST /api/report?since=&until=&group=&projects=&family=&narrate= -> {job_id, status:"running"}
  // (ticket 41). Params are QUERY params (the endpoint reads them from the query string, NOT a
  // JSON body) - see postForm. Exactly one selection axis (group | projects | family) should be
  // passed; `projects` is a comma-joined slug list. `narrate` is sent explicitly true/false since
  // the endpoint's own default is True but the UI defaults it OFF.
  startReport({ since, until, group, projects, family, narrate } = {}) {
    return postForm("/api/report", {
      since,
      until,
      group,
      projects,
      family,
      narrate: narrate ? "true" : "false",
    });
  },

  // GET /api/report/{job_id} -> {status, progress[], result, detail} (ticket 41 poll)
  reportStatus(jobId) {
    return getJSON(`/api/report/${encodeURIComponent(jobId)}`);
  },

  // ----------------------------------------------------------------- deep dive (Plan C, brief 11)
  // Every deep-dive route reads its params as a QUERY string (postForm), matching the report/harvest
  // trigger routes; each POST returns {job_id, status:"running"} and is polled via diveJob. See
  // worklog/web.py's deep-dive routes for the exact shapes.

  // POST /api/deep-dive/recon?slug=&<knobs> -> {job_id, status}
  reconDive({ slug, length, register, stack, audience, emphasis, format } = {}) {
    return postForm("/api/deep-dive/recon", {
      slug, length, register, stack, audience, emphasis, format,
    });
  },

  // POST /api/deep-dive?slug=&steer=&<knobs>&since=&until= -> {job_id, status}
  startDive({ slug, steer, length, register, stack, audience, emphasis, format, since, until } = {}) {
    return postForm("/api/deep-dive", {
      slug, steer, length, register, stack, audience, emphasis, format, since, until,
    });
  },

  // POST /api/deep-dive/{dive_id}/revise?steer=&<knobs> -> {job_id, status}. Only the fields
  // actually passed become overrides (postForm omits undefined/empty), so a bare {steer} revise
  // keeps every knob from the parent dive.
  reviseDive(diveId, { steer, length, register, stack, audience, emphasis, format } = {}) {
    return postForm(`/api/deep-dive/${encodeURIComponent(diveId)}/revise`, {
      steer, length, register, stack, audience, emphasis, format,
    });
  },

  // GET /api/deep-dive/job/{job_id} -> {status, progress[], result, detail}
  diveJob(jobId) {
    return getJSON(`/api/deep-dive/job/${encodeURIComponent(jobId)}`);
  },

  // GET /api/deep-dive/{slug} -> {slug, latest, lint[], stale, history[]}
  diveLatest(slug) {
    return getJSON(`/api/deep-dive/${encodeURIComponent(slug)}`);
  },

  // GET /api/deep-dive/dive/{id} -> the full dive (_dive_public shape), for rendering an older
  // version selected from the history (brief 12).
  diveById(id) {
    return getJSON(`/api/deep-dive/dive/${encodeURIComponent(id)}`);
  },

  // GET /api/deep-dive/{slug}/staleness -> {has_dive, stale, dive_date, landed_since,
  // published_dive, published_mdx} - the staleness banner + the diff's published-mdx target.
  diveStaleness(slug) {
    return getJSON(`/api/deep-dive/${encodeURIComponent(slug)}/staleness`);
  },

  // GET /api/deep-dive/seed/{slug} -> the seed row or null
  getSeed(slug) {
    return getJSON(`/api/deep-dive/seed/${encodeURIComponent(slug)}`);
  },

  // PUT /api/deep-dive/seed/{slug} {visibility, origin_note, must_include, must_avoid} -> stored row
  putSeed(slug, { visibility, origin_note, must_include, must_avoid } = {}) {
    return putJSON(`/api/deep-dive/seed/${encodeURIComponent(slug)}`, {
      visibility, origin_note, must_include, must_avoid,
    });
  },

  // POST /api/narrate {result} -> {narration: string|null} (ticket 25). null = api-router
  // unconfigured/unreachable; the caller keeps its data and shows an "unavailable" note.
  narrate(result) {
    return postJSON("/api/narrate", { result });
  },

  // POST /api/login {password} -> {ok:true} + sets the session cookie, or throws ApiError(401)
  // on a wrong password. Called only from login.html, which is not part of this SPA bundle -
  // exported here anyway for symmetry / in case a future in-SPA login form wants it.
  login(password) {
    return postJSON("/api/login", { password });
  },

  // POST /api/logout -> {ok:true}, deletes the session row + clears the cookie.
  logout() {
    return postJSON("/api/logout", {});
  },

  // POST /api/admin/password {current_password, new_password} -> {ok:true}, or throws
  // ApiError(401) on a wrong current password / ApiError(400) on a too-short new password.
  changePassword(currentPassword, newPassword) {
    return postJSON("/api/admin/password", {
      current_password: currentPassword,
      new_password: newPassword,
    });
  },
};

export { ApiError };
