// Minimal hash router. Build-free vanilla JS SPA (AGENTS.md's locked frontend decision), so
// routing is a small hand-rolled dispatcher rather than a framework router - hash-based so a
// deep link like '#/project/rejog-ios' works with plain static-file hosting (no server-side
// history-API fallback route needed from worklog/web.py's StaticFiles mount).
//
// A route is {pattern, render}. `pattern` is a '/'-separated template with ':param' segments
// (e.g. '/project/:slug'). `render(params, query, root)` mounts a page into `root` and may
// return a cleanup function, called before the next route mounts (so a page can cancel
// in-flight fetches/timers rather than leaking them across navigations).

const routes = [];
let currentCleanup = null;
let rootEl = null;

export function registerRoute(pattern, render) {
  routes.push({ pattern, render, segments: pattern.split("/").filter(Boolean) });
}

function matchRoute(path) {
  const segs = path.split("/").filter(Boolean);
  for (const r of routes) {
    if (r.segments.length !== segs.length) continue;
    const params = {};
    let ok = true;
    for (let i = 0; i < segs.length; i++) {
      const rs = r.segments[i];
      if (rs.startsWith(":")) {
        params[rs.slice(1)] = decodeURIComponent(segs[i]);
      } else if (rs !== segs[i]) {
        ok = false;
        break;
      }
    }
    if (ok) return { route: r, params };
  }
  return null;
}

function parseHash() {
  let hash = window.location.hash || "#/dashboard";
  hash = hash.slice(1); // drop '#'
  const [path, queryStr] = hash.split("?");
  const query = Object.fromEntries(new URLSearchParams(queryStr || ""));
  return { path: path || "/dashboard", query };
}

async function dispatch() {
  const { path, query } = parseHash();
  const match = matchRoute(path);

  if (typeof currentCleanup === "function") {
    try {
      currentCleanup();
    } catch (_) {
      /* best-effort cleanup */
    }
  }
  currentCleanup = null;

  rootEl.textContent = "";
  updateNavActive(path);

  if (!match) {
    const div = document.createElement("div");
    div.className = "empty-state";
    div.textContent = `Unknown page: ${path}`;
    rootEl.appendChild(div);
    return;
  }

  const result = match.route.render(match.params, query, rootEl);
  if (result && typeof result.then === "function") {
    currentCleanup = await result;
  } else {
    currentCleanup = result;
  }
}

function updateNavActive(path) {
  const top = "/" + (path.split("/").filter(Boolean)[0] || "dashboard");
  document.querySelectorAll(".app-nav a").forEach((a) => {
    a.classList.toggle("active", a.getAttribute("data-route") === top);
  });
}

export function navigate(path) {
  window.location.hash = "#" + path;
}

export function startRouter(root) {
  rootEl = root;
  window.addEventListener("hashchange", dispatch);
  dispatch();
}
