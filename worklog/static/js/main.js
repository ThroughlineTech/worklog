// SPA bootstrap: app shell (header/nav/theme toggle) + route registration. Build-free vanilla
// JS loaded as native ES modules (no bundler) - see worklog/web.py for how this directory is
// mounted at '/'.

import { api } from "./api.js";
import { initTheme, mountThemeToggle } from "./theme.js";
import { mountNarrateToggle } from "./narration.js";
import { startRouter } from "./router.js";
import { renderDashboard } from "./pages/dashboard.js";
import { renderTimeline } from "./pages/timeline.js";
import { renderSpotlight } from "./pages/spotlight.js";
import { renderSimultaneity } from "./pages/simultaneity.js";
import { renderQuery } from "./pages/query.js";
import { renderReport } from "./pages/report.js";
import { renderDeepDive } from "./pages/deepdive.js";
import { renderAdmin } from "./pages/admin.js";

initTheme();

const NAV = [
  ["/dashboard", "Dashboard"],
  ["/timeline", "Timeline"],
  ["/simultaneity", "Simultaneity"],
  ["/query", "Query"],
  ["/report", "Report"],
  ["/deep-dive", "Deep Dive"],
  ["/admin", "Admin"],
];

function buildShell() {
  const header = document.createElement("header");
  header.className = "app-header";

  const title = document.createElement("h1");
  title.className = "app-title";
  title.textContent = "Throughline Worklog";
  header.appendChild(title);

  const nav = document.createElement("nav");
  nav.className = "app-nav";
  for (const [path, label] of NAV) {
    const a = document.createElement("a");
    a.href = "#" + path;
    a.dataset.route = path;
    a.textContent = label;
    nav.appendChild(a);
  }
  header.appendChild(nav);

  const narrateSlot = document.createElement("div");
  header.appendChild(narrateSlot);
  mountNarrateToggle(narrateSlot);

  const themeSlot = document.createElement("div");
  header.appendChild(themeSlot);
  mountThemeToggle(themeSlot);

  const logoutBtn = document.createElement("button");
  logoutBtn.type = "button";
  logoutBtn.className = "logout-btn";
  logoutBtn.textContent = "Log out";
  logoutBtn.addEventListener("click", async () => {
    logoutBtn.disabled = true;
    try {
      await api.logout();
    } catch (_) {
      /* best-effort: even if the request fails, still send the browser to the login page -
         the cookie is either already gone or about to be rejected by the next gated request. */
    }
    window.location.href = "/login.html";
  });
  header.appendChild(logoutBtn);

  document.body.appendChild(header);

  const main = document.createElement("main");
  main.className = "app-main";
  main.id = "app-root";
  document.body.appendChild(main);

  return main;
}

const root = buildShell();

import { registerRoute } from "./router.js";
registerRoute("/dashboard", renderDashboard);
registerRoute("/timeline", renderTimeline);
registerRoute("/project/:slug", renderSpotlight);
registerRoute("/simultaneity", renderSimultaneity);
registerRoute("/query", renderQuery);
registerRoute("/report", renderReport);
registerRoute("/deep-dive", renderDeepDive);
registerRoute("/admin", renderAdmin);

startRouter(root);
