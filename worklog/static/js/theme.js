// Theme control: `prefers-color-scheme` is the baseline (tokens.css handles that with no JS
// at all); this module adds the "nice-to-have" manual override the dataviz skill recommends
// ("dark mode is selected, not an automatic flip"). Preference persists in localStorage as
// 'system' | 'light' | 'dark' and is applied as documentElement.dataset.theme, which
// tokens.css's :root[data-theme="..."] rules win over the OS media query in both directions.

const STORAGE_KEY = "worklog-theme";

function apply(pref) {
  const root = document.documentElement;
  if (pref === "light" || pref === "dark") {
    root.setAttribute("data-theme", pref);
  } else {
    root.removeAttribute("data-theme");
  }
}

export function getThemePreference() {
  return localStorage.getItem(STORAGE_KEY) || "system";
}

export function setThemePreference(pref) {
  localStorage.setItem(STORAGE_KEY, pref);
  apply(pref);
}

export function initTheme() {
  apply(getThemePreference());
}

export function mountThemeToggle(container) {
  const wrap = document.createElement("div");
  wrap.className = "theme-toggle";
  wrap.setAttribute("role", "group");
  wrap.setAttribute("aria-label", "Theme");

  const options = [
    ["system", "Auto"],
    ["light", "Light"],
    ["dark", "Dark"],
  ];

  function render() {
    wrap.textContent = "";
    const current = getThemePreference();
    for (const [value, label] of options) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = label;
      if (value === current) btn.classList.add("active");
      btn.addEventListener("click", () => {
        setThemePreference(value);
        render();
      });
      wrap.appendChild(btn);
    }
  }

  render();
  container.appendChild(wrap);
}
