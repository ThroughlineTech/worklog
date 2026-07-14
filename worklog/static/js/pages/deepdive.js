// Page 8: Deep Dive (ticket 68, Plan C brief 11) - the whole steering loop for ONE project's deep
// dive, in the browser, with no shell: pick a project, Recon it, read the recon card, turn the
// knobs, type a steer, Generate, watch progress, read the rendered dive, see what lint caught, and
// download the .md / .mdx. A rendered dive also carries its own Revise control (a steer box + a
// button) so revision is a response to READING, not a parameter set up front.
//
// Mechanics are a deliberate near-copy of pages/report.js: recon/draft/revise are long server jobs
// (worklog/web.py's POST /api/deep-dive*), so this page STARTS a job, POLLS
// GET /api/deep-dive/job/{id} on an interval, streams progress, and renders on completion. The
// poll loop, the in-flight guard, and the cleanup return that clears the interval are all lifted
// from report.js so navigating away cannot leak a timer. Rendering is theme-aware for free: every
// surface reuses the token-driven classes (stat-card, filter-row, markdown-body, error-note, ...)
// that already restyle under light/dark via css/tokens.css.
//
// After any generation the page reloads the FULL dive row via GET /api/deep-dive/{slug} (markdown +
// mdx + parsed lint) and renders from that ONE shape, so the .mdx download has real content and the
// same render path is reusable by brief 12 (staleness/history) for showing an older version.

import { api } from "../api.js";
import { emptyState } from "../charts.js";
import { selectControl, textControl, buttonGroup } from "../filters.js";
import { renderMarkdown } from "../markdown.js";

const KNOBS = [
  ["length", "Length", [["short", "Short"], ["medium", "Medium"], ["long", "Long"]]],
  ["register", "Register", [["narrative", "Narrative"], ["balanced", "Balanced"], ["technical", "Technical"]]],
  ["stack", "Stack", [["hidden", "Hidden"], ["inline", "Inline"], ["explicit", "Explicit"]]],
  ["audience", "Audience", [["client", "Client"], ["recruiter", "Recruiter"], ["peer", "Peer"]]],
  ["format", "Format", [["md", "Markdown"], ["mdx", "MDX"]]],
];

const VISIBILITIES = ["public-live", "public-prototype", "private-active", "backlog"];

export function renderDeepDive(params, query, root) {
  let cancelled = false;
  let pollTimer = null;

  // selection + knob state (defaults match the engine's DeepDiveParams / the CLI flags)
  let projects = [];
  let selSlug = "";
  const knobs = { length: "medium", register: "balanced", stack: "inline", audience: "client", format: "md" };
  let emphasis = "";
  let steer = "";
  let currentDiveId = null; // the id of the dive currently displayed (the revise target)
  let reviseBtn = null; // the in-dive Revise button, so setBusy can disable it too
  let publishedMdx = null; // the site's currently published mdx (the diff target), or null
  let historyRows = []; // the project's version history (brief 12), cached for re-highlighting

  // ------------------------------------------------------------------ shell
  const title = document.createElement("h2");
  title.className = "page-title";
  title.textContent = "Deep Dive";
  root.appendChild(title);

  const sub = document.createElement("p");
  sub.className = "page-sub";
  sub.textContent =
    "Recon a project, turn the knobs, steer, and generate a deep dive. Revision happens on the rendered dive.";
  root.appendChild(sub);

  // Staleness banner (brief 12): filled when the project's latest dive predates the current corpus.
  const bannerSlot = document.createElement("div");
  root.appendChild(bannerSlot);

  // Row 1: project picker + Recon
  const pickRow = document.createElement("div");
  pickRow.className = "filter-row";
  root.appendChild(pickRow);

  const pickerSlot = document.createElement("div");
  pickRow.appendChild(pickerSlot);

  const reconBtn = document.createElement("button");
  reconBtn.type = "button";
  reconBtn.className = "table-toggle report-generate";
  reconBtn.textContent = "Recon";
  reconBtn.addEventListener("click", onRecon);
  pickRow.appendChild(reconBtn);

  const spacer = document.createElement("div");
  spacer.className = "spacer";
  pickRow.appendChild(spacer);

  const status = document.createElement("span");
  status.className = "filter-status";
  pickRow.appendChild(status);

  const reconSlot = document.createElement("div");
  root.appendChild(reconSlot);

  const seedSlot = document.createElement("div");
  root.appendChild(seedSlot);

  // Row 2: knobs + emphasis
  const knobRow = document.createElement("div");
  knobRow.className = "filter-row";
  root.appendChild(knobRow);

  for (const [key, label, options] of KNOBS) {
    buttonGroup(knobRow, {
      labelText: label,
      options,
      value: knobs[key],
      onChange: (v) => {
        knobs[key] = v;
      },
    });
  }
  textControl(knobRow, {
    labelText: "Emphasis",
    value: emphasis,
    placeholder: "what to foreground",
    onChange: (v) => {
      emphasis = v;
    },
  });

  // Steer + Generate
  const steerWrap = document.createElement("div");
  steerWrap.className = "deepdive-steer";
  const steerLabel = document.createElement("label");
  steerLabel.textContent = "Steer (subordinate to the guidelines)";
  const steerInput = document.createElement("textarea");
  steerInput.rows = 2;
  steerInput.placeholder = "a last, subordinate steer for the whole dive";
  steerInput.addEventListener("input", () => {
    steer = steerInput.value;
  });
  steerLabel.appendChild(steerInput);
  steerWrap.appendChild(steerLabel);

  const genBtn = document.createElement("button");
  genBtn.type = "button";
  genBtn.className = "table-toggle report-generate deepdive-generate";
  genBtn.textContent = "Generate";
  genBtn.addEventListener("click", onGenerate);
  steerWrap.appendChild(genBtn);
  root.appendChild(steerWrap);

  const errorSlot = document.createElement("div");
  root.appendChild(errorSlot);

  const progressBox = document.createElement("div");
  root.appendChild(progressBox);

  const diveSlot = document.createElement("div");
  root.appendChild(diveSlot);

  // Version history (brief 12): every dive for the project, each selectable for display.
  const historySlot = document.createElement("div");
  root.appendChild(historySlot);

  loadProjects();

  // ------------------------------------------------------------------ project picker
  async function loadProjects() {
    pickerSlot.textContent = "";
    pickerSlot.appendChild(noteEl("Loading projects..."));
    let p;
    try {
      p = await api.projects();
    } catch (err) {
      if (cancelled) return;
      pickerSlot.textContent = "";
      showError(`Could not load projects: ${err.message}`);
      reconBtn.disabled = true;
      genBtn.disabled = true;
      return;
    }
    if (cancelled) return;
    projects = p || [];
    selSlug = projects.length ? projects[0].project_slug : "";
    pickerSlot.textContent = "";
    if (!projects.length) {
      pickerSlot.appendChild(noteEl("No projects."));
      reconBtn.disabled = true;
      genBtn.disabled = true;
      return;
    }
    selectControl(pickerSlot, {
      labelText: "Project",
      options: projects.map((x) => [x.project_slug, projectLabel(x)]),
      value: selSlug,
      onChange: (v) => {
        selSlug = v;
        onProjectChange();
      },
    });
    // Auto-load the first project's STORED state on mount (the picker's onChange only fires on a
    // user switch), so opening the page already shows the current project's last recon and dive.
    loadProjectState(selSlug);
  }

  function projectLabel(p) {
    return p.display_name ? `${p.display_name} (${p.project_slug})` : p.project_slug;
  }

  function onProjectChange() {
    // A new project invalidates everything shown for the old one. Stop any in-flight job first so
    // its poll cannot land back and render project A's dive against project B's selection; the
    // per-job slug guard in onReconDone/onDiveDone is the belt to this suspenders.
    stopPolling();
    setBusy(false);
    progressBox.textContent = "";
    currentDiveId = null;
    reviseBtn = null;
    publishedMdx = null;
    historyRows = [];
    reconSlot.textContent = "";
    seedSlot.textContent = "";
    diveSlot.textContent = "";
    bannerSlot.textContent = "";
    historySlot.textContent = "";
    showError("");
    // Pull whatever is already STORED for this project - the latest recon and the latest dive - so
    // landing on a project shows its last recon without re-running one (ticket 72). No dispatch.
    loadProjectState(selSlug);
  }

  // Load the project's STORED state (latest recon + latest dive + history) with no dispatch, and
  // render it: a stored recon comes back as a reusable card (with a Refresh control), the latest
  // dive renders as prose, and the history lists every version. A fresh project (no rows) or a read
  // failure just leaves the cleared page. This is the "pull a stored recon and re-use it" path.
  async function loadProjectState(slug) {
    if (!slug) return;
    const jobSlug = slug;
    let data;
    try {
      data = await api.diveLatest(slug);
    } catch (_) {
      return; // nothing stored yet, or a transient read failure; the page stays in its empty state
    }
    if (cancelled || jobSlug !== selSlug) return;
    historyRows = (data && data.history) || [];
    if (data && data.recon) {
      renderReconCard(data.recon, { stored: true });
      let seed = null;
      try {
        seed = await api.getSeed(slug);
      } catch (_) {
        /* the seed editor still renders empty if this read fails */
      }
      if (cancelled || jobSlug !== selSlug) return;
      renderSeedEditor(seed);
    }
    if (data && data.latest) {
      await loadStaleness(slug); // sets publishedMdx before renderDive builds the diff control
      if (cancelled || jobSlug !== selSlug) return;
      renderDive(data.latest);
      renderHistory(historyRows, data.latest.id);
    } else {
      renderHistory(historyRows, null);
    }
  }

  // ------------------------------------------------------------------ jobs + polling
  // ONE poll path for recon/draft/revise (all three poll GET /api/deep-dive/job/{id}). onDone
  // receives the finished job's result dict; the caller decides what to render.

  function startPolling(jobId, onDone) {
    stopPolling();
    let inFlight = false;
    async function poll() {
      if (inFlight || cancelled) return;
      inFlight = true;
      let body;
      try {
        body = await api.diveJob(jobId);
      } catch (err) {
        inFlight = false;
        if (cancelled) return;
        stopPolling();
        setBusy(false);
        progressBox.textContent = "";
        showError(`Polling failed: ${err.message}`);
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
        showError(body.detail || "Generation failed.");
      } else if (body.status === "done") {
        onDone(body.result);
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
    head.textContent = "Working...";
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

  // ------------------------------------------------------------------ recon

  async function onRecon() {
    if (!selSlug) {
      showError("Select a project first.");
      return;
    }
    stopPolling();
    showError("");
    reconSlot.textContent = "";
    progressBox.textContent = "";
    setBusy(true);
    let started;
    try {
      started = await api.reconDive({ slug: selSlug, ...knobs, emphasis });
    } catch (err) {
      if (cancelled) return;
      setBusy(false);
      showError(`Could not start recon: ${err.message}`);
      return;
    }
    if (cancelled) return;
    const jobSlug = selSlug; // guard against a project switch landing this result on the wrong slug
    renderProgress(["Recon started..."]);
    startPolling(started.job_id, (result) => onReconDone(result, jobSlug));
  }

  async function onReconDone(result, jobSlug) {
    if (jobSlug !== selSlug) return; // the operator switched projects mid-job; drop this result
    renderReconCard(result);
    // Load the current seed so the editor below the card is pre-filled and re-runs show the origin.
    let seed = null;
    try {
      seed = await api.getSeed(jobSlug);
    } catch (_) {
      /* the seed editor still renders empty if this read fails */
    }
    if (cancelled || jobSlug !== selSlug) return;
    renderSeedEditor(seed);
    // Surface the staleness banner + version history for any EXISTING dive of this project.
    await loadStaleness(jobSlug);
    await loadHistory(jobSlug);
  }

  function renderReconCard(result, opts = {}) {
    reconSlot.textContent = "";
    const card = document.createElement("div");
    card.className = "stat-card deepdive-recon";

    const h = document.createElement("h3");
    h.textContent = `${result.display_name || result.slug} (${result.slug})`;
    card.appendChild(h);

    const meta = document.createElement("div");
    meta.className = "hint";
    const counts = result.counts || {};
    const countStr = Object.entries(counts).map(([k, v]) => `${k}=${v}`).join(", ") || "no counts";
    meta.textContent = `prompt ${result.prompt_version || "?"} | ${countStr} | visibility: ${result.visibility_guess || "unset"}`;
    card.appendChild(meta);

    // A STORED (pulled, not freshly run) recon: say when it was written, flag staleness, and offer a
    // one-click Refresh (a fresh recon). This is what makes a stored recon reusable AND refreshable.
    if (opts.stored) {
      const banner = document.createElement("div");
      banner.className = result.stale ? "deepdive-recon-stored stale" : "deepdive-recon-stored";
      const when = result.created_utc
        ? String(result.created_utc).slice(0, 16).replace("T", " ")
        : "an earlier run";
      const txt = document.createElement("span");
      txt.textContent = result.stale
        ? `Stored recon from ${when}. The corpus has moved since - `
        : `Stored recon from ${when}, reused without re-running. `;
      banner.appendChild(txt);
      const refresh = document.createElement("button");
      refresh.type = "button";
      refresh.className = "linklike";
      refresh.textContent = result.stale ? "refresh it" : "Refresh recon";
      refresh.addEventListener("click", onRecon);
      banner.appendChild(refresh);
      if (result.stale) banner.appendChild(document.createTextNode(" to pick up what landed."));
      card.appendChild(banner);
    }

    if (result.positioning) {
      const pos = document.createElement("p");
      pos.className = "deepdive-positioning";
      pos.textContent = result.positioning;
      card.appendChild(pos);
    }

    const pub = result.published_dive || {};
    if (pub.exists) {
      const pnote = document.createElement("div");
      pnote.className = "hint";
      pnote.textContent = pub.updated
        ? `A deep dive is already published for this project (updated ${pub.updated}).`
        : "A deep dive is already published for this project.";
      card.appendChild(pnote);
    }

    // Missing origin: the recon result's gaps NAME it ("no origin story on file"), and origin
    // candidates are empty when there is no seed. Surface a callout that links to the seed editor.
    const origins = result.origin_candidates || [];
    if (!origins.length) {
      const miss = document.createElement("div");
      miss.className = "deepdive-missing";
      const txt = document.createElement("span");
      txt.textContent = "No origin story on file. A dive needs a human origin seed - ";
      const link = document.createElement("button");
      link.type = "button";
      link.className = "linklike";
      link.textContent = "add one below";
      link.addEventListener("click", () => {
        seedSlot.scrollIntoView({ behavior: "smooth", block: "start" });
        const first = seedSlot.querySelector("textarea, select");
        if (first) first.focus();
      });
      miss.append(txt, link, document.createTextNode("."));
      card.appendChild(miss);
    } else {
      card.appendChild(sectionList("Origin candidates", origins));
    }

    if ((result.stack || []).length) {
      card.appendChild(sectionList("Stack", result.stack));
    }
    if ((result.outline || []).length) {
      const items = result.outline.map((s) => (s.note ? `${s.title}: ${s.note}` : s.title));
      card.appendChild(sectionList("Outline", items));
    }
    if ((result.gaps || []).length) {
      card.appendChild(sectionList("Gaps", result.gaps));
    }
    if (result.notable_activity) {
      const na = document.createElement("div");
      na.className = "hint deepdive-notable";
      na.textContent = result.notable_activity;
      card.appendChild(na);
    }

    reconSlot.appendChild(card);
  }

  function sectionList(heading, items) {
    const wrap = document.createElement("div");
    wrap.className = "deepdive-section";
    const hd = document.createElement("div");
    hd.className = "section-heading";
    hd.textContent = heading;
    wrap.appendChild(hd);
    const ul = document.createElement("ul");
    ul.className = "deepdive-list";
    for (const it of items) {
      const li = document.createElement("li");
      li.textContent = it;
      ul.appendChild(li);
    }
    wrap.appendChild(ul);
    return wrap;
  }

  // ------------------------------------------------------------------ seed editor

  function renderSeedEditor(seed) {
    seedSlot.textContent = "";
    const card = document.createElement("div");
    card.className = "stat-card deepdive-seed";

    const hd = document.createElement("div");
    hd.className = "section-heading";
    hd.textContent = "Origin seed";
    card.appendChild(hd);

    const visLabel = document.createElement("label");
    visLabel.className = "deepdive-field";
    visLabel.appendChild(spanEl("Visibility"));
    const visSelect = document.createElement("select");
    for (const v of ["", ...VISIBILITIES]) {
      const opt = document.createElement("option");
      opt.value = v;
      opt.textContent = v || "(unset)";
      if (seed && seed.visibility === v) opt.selected = true;
      visSelect.appendChild(opt);
    }
    visLabel.appendChild(visSelect);
    card.appendChild(visLabel);

    const originArea = seedField(card, "Origin note", seed ? seed.origin_note : "", 4);
    const includeArea = seedField(card, "Must include", seed ? seed.must_include : "", 2);
    const avoidArea = seedField(card, "Must avoid", seed ? seed.must_avoid : "", 2);

    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "table-toggle";
    saveBtn.textContent = "Save seed";
    card.appendChild(saveBtn);

    const msg = document.createElement("div");
    msg.className = "hint deepdive-seed-msg";
    card.appendChild(msg);

    saveBtn.addEventListener("click", async () => {
      saveBtn.disabled = true;
      msg.className = "hint deepdive-seed-msg";
      msg.textContent = "Saving...";
      try {
        await api.putSeed(selSlug, {
          visibility: visSelect.value || null,
          origin_note: originArea.value || null,
          must_include: includeArea.value || null,
          must_avoid: avoidArea.value || null,
        });
      } catch (err) {
        msg.className = "error-note deepdive-seed-msg";
        msg.textContent = `Could not save seed: ${err.message}`;
        saveBtn.disabled = false;
        return;
      }
      if (cancelled) return;
      msg.textContent = "Saved. Re-running recon to pick up the origin...";
      saveBtn.disabled = false;
      // Re-run recon so the seeded origin shows immediately (acceptance: save + re-recon = origin).
      onRecon();
    });

    seedSlot.appendChild(card);
  }

  function seedField(card, labelText, value, rows) {
    const label = document.createElement("label");
    label.className = "deepdive-field";
    label.appendChild(spanEl(labelText));
    const area = document.createElement("textarea");
    area.rows = rows;
    area.value = value || "";
    label.appendChild(area);
    card.appendChild(label);
    return area;
  }

  // ------------------------------------------------------------------ generate + revise

  async function onGenerate() {
    if (!selSlug) {
      showError("Select a project first.");
      return;
    }
    stopPolling();
    showError("");
    diveSlot.textContent = "";
    progressBox.textContent = "";
    setBusy(true);
    let started;
    try {
      started = await api.startDive({ slug: selSlug, steer, ...knobs, emphasis });
    } catch (err) {
      if (cancelled) return;
      setBusy(false);
      showError(`Could not start generation: ${err.message}`);
      return;
    }
    if (cancelled) return;
    const jobSlug = selSlug;
    renderProgress(["Draft started..."]);
    startPolling(started.job_id, () => onDiveDone(jobSlug));
  }

  async function onDiveDone(jobSlug) {
    if (jobSlug !== selSlug) return; // a project switch happened mid-job; drop this result
    // The job succeeded; load the full latest dive row (markdown + mdx + parsed lint) and render it.
    let data;
    try {
      data = await api.diveLatest(jobSlug);
    } catch (err) {
      if (cancelled || jobSlug !== selSlug) return;
      showError(`Generated, but could not load the dive: ${err.message}`);
      return;
    }
    if (cancelled || jobSlug !== selSlug) return;
    if (!data || !data.latest) {
      emptyState(diveSlot, "No dive was produced.");
      return;
    }
    // Load staleness (banner + the published mdx the diff needs) BEFORE rendering so renderDive's
    // diff control knows whether a published version exists to diff against.
    await loadStaleness(jobSlug);
    if (cancelled || jobSlug !== selSlug) return;
    historyRows = data.history || [];
    renderDive(data.latest);
    renderHistory(historyRows, data.latest.id);
  }

  // ------------------------------------------------------------------ staleness + history (brief 12)

  async function loadStaleness(jobSlug) {
    let st = null;
    try {
      st = await api.diveStaleness(jobSlug);
    } catch (_) {
      /* staleness is an enhancement; never block the page if the endpoint fails */
    }
    if (cancelled || jobSlug !== selSlug) return;
    publishedMdx = st ? st.published_mdx : null;
    renderStalenessBanner(st);
  }

  async function loadHistory(jobSlug) {
    let data = null;
    try {
      data = await api.diveLatest(jobSlug);
    } catch (_) {
      /* history is an enhancement; degrade silently */
    }
    if (cancelled || jobSlug !== selSlug) return;
    historyRows = (data && data.history) || [];
    renderHistory(historyRows, currentDiveId);
  }

  function renderStalenessBanner(st) {
    bannerSlot.textContent = "";
    if (!st || !st.has_dive || !st.stale) return; // only when the latest dive is actually stale
    const banner = document.createElement("div");
    banner.className = "deepdive-banner";

    const head = document.createElement("div");
    head.className = "deepdive-banner-head";
    const when = st.dive_date ? ` (written ${String(st.dive_date).slice(0, 10)})` : "";
    head.textContent = `The latest dive${when} predates the current corpus.`;
    banner.appendChild(head);

    const landed = st.landed_since || {};
    const bits = [];
    if (landed.commits) bits.push(`${landed.commits} commit${landed.commits === 1 ? "" : "s"}`);
    if ((landed.releases || []).length) bits.push(`${landed.releases.length} release${landed.releases.length === 1 ? "" : "s"}`);
    if ((landed.tickets || []).length) bits.push(`${landed.tickets.length} completed ticket${landed.tickets.length === 1 ? "" : "s"}`);
    const summary = document.createElement("div");
    summary.className = "hint";
    summary.textContent = bits.length
      ? `Since then: ${bits.join(", ")}.`
      : "The corpus files changed since then (no new commits, releases, or completed tickets in the interval).";
    banner.appendChild(summary);

    if ((landed.tickets || []).length) {
      banner.appendChild(sectionList("Completed since", landed.tickets.map((t) => `${t.identifier || ""} ${t.title || ""}`.trim())));
    }
    if ((landed.releases || []).length) {
      banner.appendChild(sectionList("Released since", landed.releases.map((r) => r.release_name || r.name || "")));
    }
    if ((landed.commit_subjects || []).length) {
      banner.appendChild(sectionList("Recent commits", landed.commit_subjects));
    }
    bannerSlot.appendChild(banner);
  }

  function renderHistory(history, activeId) {
    historySlot.textContent = "";
    if (!history.length) return;
    const hd = document.createElement("div");
    hd.className = "section-heading";
    hd.textContent = "Version history";
    historySlot.appendChild(hd);

    const list = document.createElement("div");
    list.className = "deepdive-history";
    for (const h of history) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "deepdive-history-row";
      if (h.id === activeId) row.classList.add("active");

      const p = h.params || {};
      const knobStr = ["length", "register", "stack", "audience", "format"].map((k) => p[k]).filter(Boolean).join("/");
      const date = String(h.created_utc || "").slice(0, 16).replace("T", " ");
      const bits = [`#${h.id}`, h.kind || "?", date];
      if (knobStr) bits.push(knobStr);
      if (h.prompt_version) bits.push(h.prompt_version);
      if (h.stale) bits.push("stale");

      const line = document.createElement("div");
      line.className = "deepdive-history-line";
      line.textContent = bits.join("  |  ");
      row.appendChild(line);
      if (h.steer) {
        const st = document.createElement("div");
        st.className = "hint";
        st.textContent = `steer: ${h.steer}`;
        row.appendChild(st);
      }
      row.addEventListener("click", () => onSelectVersion(h.id));
      list.appendChild(row);
    }
    historySlot.appendChild(list);
  }

  async function onSelectVersion(id) {
    const jobSlug = selSlug;
    let dive;
    try {
      dive = await api.diveById(id);
    } catch (err) {
      if (cancelled || jobSlug !== selSlug) return;
      showError(`Could not load dive #${id}: ${err.message}`);
      return;
    }
    if (cancelled || jobSlug !== selSlug) return;
    // A recon row's body is a JSON result, not prose: render it as a recon CARD (reusing the stored
    // path), never as markdown. A draft/revision renders as the prose dive.
    if (dive.kind === "recon" && dive.recon) {
      renderReconCard(dive.recon, { stored: true });
      renderHistory(historyRows, dive.id); // re-highlight the selected version
      reconSlot.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    renderDive(dive); // sets currentDiveId = dive.id
    renderHistory(historyRows, dive.id); // re-highlight the selected version
    diveSlot.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderDive(dive) {
    diveSlot.textContent = "";
    currentDiveId = dive.id;

    const heading = document.createElement("div");
    heading.className = "section-heading";
    heading.textContent = `Deep dive (${dive.kind || "draft"})`;
    diveSlot.appendChild(heading);

    // Download bar: .md always; .mdx only when this dive has an mdx body (format was mdx).
    const bar = document.createElement("div");
    bar.className = "report-actions";
    bar.appendChild(downloadBtn("Download .md", dive.markdown || "", `${selSlug}-deep-dive.md`, "text/markdown"));
    if (dive.mdx) {
      bar.appendChild(downloadBtn("Download .mdx", dive.mdx, `${selSlug}-deep-dive.mdx`, "text/mdx"));
    }
    diveSlot.appendChild(bar);

    renderLintPanel(dive.lint || []);

    if (!dive.markdown) {
      emptyState(diveSlot, "This dive has no prose (generation was unavailable).");
    } else {
      const mdCard = document.createElement("div");
      mdCard.className = "chart-card report-markdown";
      mdCard.appendChild(renderMarkdown(dive.markdown));
      diveSlot.appendChild(mdCard);
    }

    renderDiffControl(dive);
    renderReviseControl();
  }

  // Diff this dive against the site's currently published mdx (brief 12). Only offered when the
  // site actually publishes a dive for this project (publishedMdx set by loadStaleness); a toggle
  // so the (potentially long) diff does not dominate the page until asked for.
  function renderDiffControl(dive) {
    if (!publishedMdx) return;
    const wrap = document.createElement("div");
    wrap.className = "deepdive-diffwrap";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "table-toggle";
    btn.textContent = "Diff vs published";
    const panel = document.createElement("div");
    let shown = false;
    btn.addEventListener("click", () => {
      shown = !shown;
      if (shown) {
        renderDiff(panel, publishedMdx, dive.mdx || dive.markdown || "");
        btn.textContent = "Hide diff";
      } else {
        panel.textContent = "";
        btn.textContent = "Diff vs published";
      }
    });
    wrap.append(btn, panel);
    diveSlot.appendChild(wrap);
  }

  function renderDiff(container, oldText, newText) {
    container.textContent = "";
    const caption = document.createElement("div");
    caption.className = "hint";
    caption.textContent = "Removed (published) vs added (this dive), line by line.";
    container.appendChild(caption);
    const pre = document.createElement("div");
    pre.className = "deepdive-diff";
    for (const r of lineDiff(oldText, newText)) {
      const line = document.createElement("div");
      line.className = r.t === "add" ? "diff-add" : r.t === "del" ? "diff-del" : "diff-ctx";
      line.textContent = (r.t === "add" ? "+ " : r.t === "del" ? "- " : "  ") + r.s;
      pre.appendChild(line);
    }
    container.appendChild(pre);
  }

  // A plain LCS line diff (no dependency - build-free SPA). Returns [{t:'ctx'|'add'|'del', s}].
  // 'del' lines are in oldText (published) only; 'add' lines are in newText (this dive) only.
  function lineDiff(oldText, newText) {
    const a = String(oldText || "").split("\n");
    const b = String(newText || "").split("\n");
    const m = a.length;
    const n = b.length;
    if (m * n > 4000000) {
      // Too large for an O(mn) table; fall back to a coarse "replaced wholesale" view.
      return [{ t: "del", s: "(published version too large to diff inline)" }, ...b.map((s) => ({ t: "add", s }))];
    }
    const dp = Array.from({ length: m + 1 }, () => new Int32Array(n + 1));
    for (let i = m - 1; i >= 0; i--) {
      for (let j = n - 1; j >= 0; j--) {
        dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    const out = [];
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (a[i] === b[j]) {
        out.push({ t: "ctx", s: a[i] });
        i++;
        j++;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        out.push({ t: "del", s: a[i] });
        i++;
      } else {
        out.push({ t: "add", s: b[j] });
        j++;
      }
    }
    while (i < m) out.push({ t: "del", s: a[i++] });
    while (j < n) out.push({ t: "add", s: b[j++] });
    return out;
  }

  function renderLintPanel(lint) {
    const panel = document.createElement("div");
    panel.className = "deepdive-lint";
    const hd = document.createElement("div");
    hd.className = "section-heading";
    hd.textContent = "Lint";
    panel.appendChild(hd);
    if (!lint.length) {
      const ok = document.createElement("div");
      ok.className = "hint";
      ok.textContent = "No lint violations.";
      panel.appendChild(ok);
    } else {
      const ul = document.createElement("ul");
      ul.className = "deepdive-list";
      for (const v of lint) {
        const li = document.createElement("li");
        li.className = v.severity === "fail" ? "deepdive-lint-fail" : "deepdive-lint-warn";
        const sev = document.createElement("strong");
        sev.textContent = `${v.severity || "?"} ${v.rule || ""}: `;
        li.append(sev, document.createTextNode(v.text || ""));
        ul.appendChild(li);
      }
      panel.appendChild(ul);
    }
    diveSlot.appendChild(panel);
  }

  function renderReviseControl() {
    const wrap = document.createElement("div");
    wrap.className = "deepdive-revise";
    const hd = document.createElement("div");
    hd.className = "section-heading";
    hd.textContent = "Revise";
    wrap.appendChild(hd);

    const label = document.createElement("label");
    label.textContent = "Steer this revision";
    const area = document.createElement("textarea");
    area.rows = 2;
    area.placeholder = "what to change - a revision reads and re-writes, no new recon";
    label.appendChild(area);
    wrap.appendChild(label);

    reviseBtn = document.createElement("button");
    reviseBtn.type = "button";
    reviseBtn.className = "table-toggle";
    reviseBtn.textContent = "Revise";
    reviseBtn.addEventListener("click", () => onRevise(area.value));
    wrap.appendChild(reviseBtn);

    diveSlot.appendChild(wrap);
  }

  async function onRevise(reviseSteer) {
    if (currentDiveId == null) return;
    stopPolling();
    showError("");
    progressBox.textContent = "";
    setBusy(true);
    let started;
    try {
      started = await api.reviseDive(currentDiveId, { steer: reviseSteer });
    } catch (err) {
      if (cancelled) return;
      setBusy(false);
      showError(`Could not start revision: ${err.message}`);
      return;
    }
    if (cancelled) return;
    const jobSlug = selSlug;
    renderProgress(["Revision started..."]);
    startPolling(started.job_id, () => onDiveDone(jobSlug));
  }

  // ------------------------------------------------------------------ small helpers

  function downloadBtn(label, text, filename, mime) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "table-toggle";
    b.textContent = label;
    b.addEventListener("click", () => {
      const blob = new Blob([text], { type: `${mime};charset=utf-8` });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    });
    return b;
  }

  function setBusy(b) {
    reconBtn.disabled = b;
    genBtn.disabled = b;
    if (reviseBtn) reviseBtn.disabled = b;
    status.textContent = b ? "Working..." : "";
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

  function spanEl(text) {
    const s = document.createElement("span");
    s.textContent = text;
    return s;
  }

  // Cleanup: stop any in-flight poll interval so navigating away cannot leak a timer (the router
  // calls this before mounting the next page).
  return () => {
    cancelled = true;
    stopPolling();
  };
}
