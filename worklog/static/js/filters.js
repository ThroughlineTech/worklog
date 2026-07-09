// Shared filter-row pieces (dataviz interaction.md: "one row, above the charts", date range
// first with presets before a custom range). Each helper renders into a container the caller
// has already placed inside a `.filter-row` and wires an onChange callback - state lives in
// the calling page, these are dumb render+wire functions only.

function todayLocal() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function daysAgoLocal(n) {
  const d = new Date();
  d.setDate(d.getDate() - n);
  const pad = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

// A preset-button + custom-date-input date range control. `presets`: [[days, label]] with a
// special days value of null meaning "All time" (omits since/until entirely).
export function dateRangeControl(container, { presets = [[30, "30d"], [90, "90d"], [180, "180d"], [null, "All time"]], initialDays = 90, onChange }) {
  const wrap = document.createElement("div");
  wrap.style.display = "flex";
  wrap.style.alignItems = "center";
  wrap.style.gap = "8px";

  const label = document.createElement("label");
  label.textContent = "Range";
  wrap.appendChild(label);

  const group = document.createElement("div");
  group.className = "preset-group";
  wrap.appendChild(group);

  const since = document.createElement("input");
  since.type = "date";
  const until = document.createElement("input");
  until.type = "date";
  until.value = todayLocal();

  let activeDays = initialDays;

  function applyPreset(days) {
    activeDays = days;
    if (days === null) {
      since.value = "";
      until.value = "";
    } else {
      since.value = daysAgoLocal(days);
      until.value = todayLocal();
    }
    [...group.children].forEach((b) => b.classList.toggle("active", Number(b.dataset.days) === (days ?? -1)));
    onChange({ since: since.value || null, until: until.value || null });
  }

  presets.forEach(([days, text]) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = text;
    btn.dataset.days = days ?? -1;
    btn.addEventListener("click", () => applyPreset(days));
    group.appendChild(btn);
  });

  const customWrap = document.createElement("label");
  customWrap.append("from ", since, " to ", until);
  wrap.appendChild(customWrap);

  function onCustomChange() {
    activeDays = "custom";
    [...group.children].forEach((b) => b.classList.remove("active"));
    onChange({ since: since.value || null, until: until.value || null });
  }
  since.addEventListener("change", onCustomChange);
  until.addEventListener("change", onCustomChange);

  container.appendChild(wrap);
  applyPreset(initialDays);

  return {
    getRange: () => ({ since: since.value || null, until: until.value || null }),
  };
}

export function selectControl(container, { labelText, options, value, onChange }) {
  const label = document.createElement("label");
  label.textContent = labelText;
  const select = document.createElement("select");
  for (const [val, text] of options) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = text;
    if (val === value) opt.selected = true;
    select.appendChild(opt);
  }
  select.addEventListener("change", () => onChange(select.value));
  label.appendChild(select);
  container.appendChild(label);
  return select;
}

export function textControl(container, { labelText, value = "", placeholder = "", onChange, debounceMs = 0 }) {
  const label = document.createElement("label");
  label.textContent = labelText;
  const input = document.createElement("input");
  input.type = "text";
  input.value = value;
  input.placeholder = placeholder;
  let t = null;
  input.addEventListener("input", () => {
    if (debounceMs) {
      clearTimeout(t);
      t = setTimeout(() => onChange(input.value), debounceMs);
    } else {
      onChange(input.value);
    }
  });
  label.appendChild(input);
  container.appendChild(label);
  return input;
}

export function buttonGroup(container, { labelText, options, value, onChange }) {
  const wrap = document.createElement("div");
  wrap.style.display = "flex";
  wrap.style.alignItems = "center";
  wrap.style.gap = "6px";
  if (labelText) {
    const label = document.createElement("label");
    label.textContent = labelText;
    wrap.appendChild(label);
  }
  const group = document.createElement("div");
  group.className = "preset-group";
  const buttons = [];
  for (const [val, text] of options) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = text;
    if (val === value) btn.classList.add("active");
    btn.addEventListener("click", () => {
      buttons.forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      onChange(val);
    });
    buttons.push(btn);
    group.appendChild(btn);
  }
  wrap.appendChild(group);
  container.appendChild(wrap);
  return wrap;
}
