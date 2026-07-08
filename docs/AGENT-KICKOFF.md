# Agent Kickoff Prompt - Worklog / Throughline Chronicle

Paste the block below into a fresh agent. Run it on **dev-windows** with the working directory set to
`~/src/_project-throughline/workflow` (so the `build` CLI picks up this repo's `.build/config.toml`).

---

You are building "Worklog" (working name: Throughline Chronicle), a self-hosted service that harvests git
history + Plane tickets + GitHub activity from all of Dan Richardson's machines into one SQLite dataset and
answers arbitrary timeline/project questions via a web UI and CLI. The complete spec is `docs/WORKFLOW.md` in
this repo - **that file is the source of truth; do not invent scope beyond it.** Your cwd is
`~/src/_project-throughline/workflow`.

STEP 1 - Orient (read, do not write code yet)
- Read `docs/WORKFLOW.md` in full.
- Read the "spec-by-example" files in `~/src/`: `PORTFOLIO_AND_TIMELINE_2026-H1.md` (Sections 3, 7, 8, 9, 10),
  `MAC-ADDENDUM.md`, `RECONCILE-MANIFEST-windows.json`, `RECONCILE-MANIFEST-mac.json`. They define the
  dedup-by-SHA invariant, the repo->project map, the hours model, and the acceptance oracle you must reproduce.
- Read `~/src/AGENTS-build-cli-instructions.md`. Ticketing goes through the `build` CLI ONLY. This repo's
  `.build/config.toml` is already configured (Plane workspace `throughline`, project
  `00000000-0000-0000-0000-000000000000`). Never use `/ticket-*` commands, the Plane MCP, or raw curl against Plane.

STEP 2 - Create the ticket hierarchy from the spec, using the build CLI
- Mirror `docs/WORKFLOW.md` Section 9 into Plane: one parent/epic ticket per Phase (0-5), and one child ticket
  per checklist item under it. Each ticket: a clear title, a description quoting the relevant spec text, and
  acceptance criteria drawn from the spec. For Phase 1 tickets, bake in the Section 8 oracle as acceptance
  criteria (union = 6,941 Dan commits / 118 active days / ~982h; dev-windows and mac share 4,881; mac-only 474).
- Size each ticket S/M/L. Prefer `build scaffold` if it exists (check `build --help` / `build scaffold --help`);
  otherwise create each with `build new - --json`. Then `build list` and post the resulting plan back to me.
- WAIT for my "go" before implementing.

STEP 3 - Build in phase order, validating against the oracle
- You are on dev-windows, which can already SSH to the mac (`devuser@192.168.1.20`) and dev-windows-2
  (`devuser@192.168.1.30`). So you can build and TEST the harvester now, before the Proxmox hub exists:
  implement Phase 1 (schema + git_mirror + git_ssh + dedup) and run it against dev-windows-local + mac + dev-windows-2.
  The gate is reproducing the Section 8 oracle. Containerizing onto the LXC is a later, human-assisted step -
  flag it, do not block on it.
- Work tickets through the build pipeline: `build chain <ID>` runs the autonomous plan -> implement -> review ->
  ship gate for a ticket (or drive the phases yourself). Keep `docs/WORKFLOW.md`'s checklists updated as you go.
- Human-gated items (create the Proxmox LXC; install OpenSSH on dev-windows and authorize the hub's key; put secrets in
  the hub `.env`; choose Tailscale vs Cloudflare Tunnel): open tickets, leave them Ready with exact instructions,
  and ping me. Do not fake or stub past them.

GUARDRAILS
- ASCII only in everything you write - code, comments, commits, tickets, docs. No em-dashes or curly quotes.
- Never hardcode secrets. Read Plane creds via the `build` CLI (from `.build/config.toml`); read any other tokens
  from env. The hub's stored-SSH-key provisioning is documented in `docs/WORKFLOW.md` Section 6.1 - follow it.
- Commit style `{TKT-ID}: short description`; no Claude co-author trailers; do not merge/deploy beyond the build
  ship gate without my say-so.
- Notify at boundaries: when a phase's tickets hit ready-for-review or done, run
  `~/src/notify.sh --event=ready-for-review` (or `--event=task-complete`) with a one-line summary.
- Start each session by reading `docs/WORKFLOW.md`, state which phase/ticket is next, and get a "go" before large
  new code.

---
