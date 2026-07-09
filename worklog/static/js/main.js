// SPA bootstrap: app shell (header/nav/theme toggle) + route registration. Build-free vanilla
// JS loaded as native ES modules (no bundler) - see worklog/web.py for how this directory is
// mounted at '/'.

import { initTheme, mountThemeToggle } from "./theme.js";
import { startRouter } from "./router.js";
import { renderDashboard } from "./pages/dashboard.js";
import { renderTimeline } from "./pages/timeline.js";
import { renderSpotlight } from "./pages/spotlight.js";
import { renderSimultaneity } from "./pages/simultaneity.js";
import { renderQuery } from "./pages/query.js";

initTheme();

const NAV = [
  ["/dashboard", "Dashboard"],
  ["/timeline", "Timeline"],
  ["/simultaneity", "Simultaneity"],
  ["/query", "Query"],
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

  const themeSlot = document.createElement("div");
  header.appendChild(themeSlot);
  mountThemeToggle(themeSlot);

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

startRouter(root);
