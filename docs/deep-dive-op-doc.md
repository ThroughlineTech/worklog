# Operation: deep-dive-generation

Add a deep-dive generator to Worklog as a sibling to the report agent: pick one project, get a fast recon pass off the stored baseline profile, steer it in plain English, and get a versioned, lint-clean deep dive stored in the database and exportable as MDX into the throughlinetech site repo. The report agent stays what it is (deterministic numbers, many projects, internal). This is voice-first, one project, external, and seeded with a real human origin story that no git corpus can supply.

## Why this exists

The site has 23 deep dives under `throughlinetech/src/content/pages/deep-dives/`, and the newest of them (`tradetrack2.mdx`) carries a literal `{/* SCAFFOLD: seeded from the H1 portfolio doc. Expand with worklog detail. */}` comment. The worklog hub already holds the detail that comment is asking for: harvested commits, tickets, PRs, releases, ranked docs, parsed manifests, and a fingerprint-gated baseline profile per project. Nothing connects the two. Every deep dive is still hand-written from memory, and the rewrite prompt's final-check list (no em-dashes, no ZRT, no fabricated numbers, Throughline present) is enforced by nothing but attention.

Reaching for `report_agent` to close that gap is the wrong move and would quietly corrupt both outputs. Its MAP prompt forbids the model from stating any count, forces a `**Stack:**` line, and is tuned for a portfolio rollup where every hard number is rendered deterministically from the slice. A deep dive wants the opposite shape: an origin story, a narrative, a Throughline, and a stack line only when asked for one. Two prompts, two output contracts, one set of plumbing.

The load-bearing problem is not prompting. `CONTENT_GUIDELINES.md` requires real origin stories and forbids invented specifics, and the $50K quote on a cabin in Welches exists in no commit message. A generator that reads only git will fabricate an origin every time. So the operation carries a human seed layer, and it backfills that layer from the deep dives already written, mapping the site repo's own content back onto the worklog projects it describes.

## Dispatch order

| Plan | Name | Depends on | Effort |
| ---- | ---- | ---------- | ------ |
| A    | Deep-dive engine | - | L |
| B    | Site content and origin seeds | A | S |
| C    | Web surface | A | M |
| D    | Export to the site repo | A | S |

A lands the module, schema, prompts, lint, and CLI, and everything else consumes it. B, C, and D are independent of each other and all depend on A's tables and public functions. Run B before trusting any generated origin story: until the seeds are backfilled, the recon pass will correctly report "no origin on file" for every project and the drafts will be structurally right and biographically empty.

## Plan A: Deep-dive engine

### Goal

After this plan, `python -m worklog.cli deep-dive <slug>` on the hub produces a lint-clean deep dive for any harvested project: a recon pass off the stored profile, a draft over the single-project corpus, a revise loop that costs one dispatch, and a versioned row in the database for every one of them. Steering happens through typed params plus a free-text steer that can reshape emphasis and length but cannot override the honesty rules or the visibility branch.

### Briefs

| # | Slug | Intent | Deps | Files |
|---|------|--------|------|-------|
| 01 | deep-dive-schema | Tables for human seeds and versioned dives, plus store helpers | - | worklog/migrations/0011_deep_dives.sql (new), worklog/store.py, tests/test_store.py |
| 02 | prompt-layer-assembly | Four-layer system prompt built deterministically from params | - | worklog/deep_dive.py (new), tests/test_deep_dive.py (new) |
| 03 | recon-pass | Fast structured recon off project_profiles, naming its own gaps | 01, 02 | worklog/deep_dive.py, tests/test_deep_dive.py |
| 04 | draft-and-revise | Full-corpus draft and corpus-free revise, both cached | 03 | worklog/deep_dive.py, tests/test_deep_dive.py |
| 05 | lint-gate | Deterministic rule check plus one repair dispatch | 04 | worklog/deep_dive.py, tests/test_deep_dive.py |
| 06 | mdx-render | Markdown and MDX rendering with valid frontmatter | 05 | worklog/deep_dive.py, tests/test_deep_dive.py |
| 07 | cli-deep-dive-verb | The `deep-dive` subcommand over the module | 06 | worklog/cli.py, tests/test_cli.py |

### Briefs - detail

#### Brief 01: deep-dive-schema

Goal: The database can hold a human-authored origin seed per project and an append-only history of every deep dive ever generated for it, so a dive is retrieved rather than regenerated, and so the system can tell an operator that a dive was written against a corpus that has since moved.

Inputs: `worklog/migrations/0009_project_profiles.sql` and `0006_report_cache.sql` for the migration idiom (CREATE TABLE IF NOT EXISTS, the header comment shape, the schema_migrations runner in `worklog/db.py`); `worklog/store.py` for the existing config-accessor style; `worklog/profile.py` `compute_fingerprint` for the fingerprint that gets stored on each dive row.

Outputs:
- `worklog/migrations/0011_deep_dives.sql` creating `deep_dive_seeds` (project_slug PK, visibility, origin_note, must_include, must_avoid, updated_utc) and `deep_dives` (id, project_slug, created_utc, kind, parent_id, params_json, steer, prompt_version, corpus_fingerprint, markdown, mdx, lint_json, narrated) plus an index on (project_slug, created_utc DESC).
- Store helpers in `worklog/store.py`: get/upsert a seed, insert a dive row, fetch the latest dive for a slug, fetch a dive by id, list a slug's version history.
- A staleness helper that compares a dive row's `corpus_fingerprint` against the project's current fingerprint and returns whether the dive predates the current corpus.

Acceptance:
- [ ] The migration applies to a fresh database and re-applying it is a no-op
- [ ] A seed round-trips through upsert and get with every field preserved
- [ ] Inserting two dives for one project preserves both and the latest fetch returns the newer one
- [ ] The staleness helper reports stale when the project's fingerprint has changed since the dive was written
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: The seed table is deliberately separate from `project_profiles`, which is machine-generated and regenerated on every fingerprint change. A seed is human-written and must survive every harvest untouched; putting the origin note in a table the profile generator upserts would eventually eat it. Dives are append-only rather than upserted for the same reason the report cache prunes rather than overwrites: the cheap thing is keeping history, the expensive thing is discovering you needed it. `corpus_fingerprint` is copied onto the dive row rather than joined at read time so a dive stays comparable against a corpus that has since moved on.

OOS:
- Any prompt text or dispatch logic (Brief 02 onward)
- Seed backfill from the existing site deep dives (Plan B owns)
- Web CRUD over the seed table (Plan C owns)
- Pruning or retention policy for old dive rows

#### Brief 02: prompt-layer-assembly

Goal: The deep-dive system prompt is assembled from four ordered layers, in code, so that a steer can reshape emphasis and length without ever being able to override the honesty rules, and so a change to the base rules is a visible, versioned event rather than an invisible edit.

Inputs: `throughlinetech/docs/CONTENT_GUIDELINES.md` (voice, honesty rules, the four visibility classes, required deep-dive sections, the ZRT rule); `DEEP_DIVE_REWRITE_PROMPT.md` (the assessment steps and the final-check list); `worklog/report_agent.py` `_MAP_SYSTEM` and `_REDUCE_SYSTEM` for the prompt register and banned-word list already in use; `worklog/report_agent.py` `_resolve_router` and `_dispatch` for the transport that later briefs reuse.

Outputs:
- `worklog/deep_dive.py` with a `PROMPT_VERSION` constant and a `build_system_prompt(params)` that concatenates: BASE (invariant voice and honesty rules, required sections, no em-dashes, no ZRT, no fabricated numbers or geography, real origins only), one VISIBILITY block of four (public-live, public-prototype, private-active, backlog), a SHAPE block rendered from the typed params, and the free-text STEER last.
- A params structure covering `length` (short 350-500 / medium 600-900 / long 1200-1800 words), `register` (narrative, balanced, technical), `stack` (hidden, inline, explicit), `audience` (client, recruiter, peer), `emphasis` (free text), `format` (md, mdx), and `steer` (free text), with defaults that reproduce a medium, balanced, public-live dive.
- Explicit text in the BASE layer stating that the STEER layer may not override the honesty rules or the visibility branch, and that a steer asking for detail a private project may not disclose is to be refused in prose.

Acceptance:
- [ ] Each of the four visibility values produces exactly one visibility block, and no other
- [ ] The private-active block instructs the model to omit languages, frameworks, repo counts, and platform targets
- [ ] Each `length` value maps to a stated word range and a corresponding max_tokens
- [ ] `stack=explicit` produces a stack instruction and `stack=hidden` produces none
- [ ] The steer text appears last in the assembled prompt and the subordination clause precedes it
- [ ] Changing `PROMPT_VERSION` changes the assembled prompt string
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: Layer order is the whole mechanism. A single hand-edited prompt blob cannot express "the steer wins on emphasis and loses on honesty", and that is precisely the property this feature needs, because the operator will type things like "more technical" at a private project. The banned-word list and the plain-declarative register are lifted from the report agent rather than reinvented so both surfaces sound like the same writer. `PROMPT_VERSION` rides into the cache key and onto every stored dive row, which makes a prompt regression traceable to the run that introduced it.

OOS:
- Recon, draft, revise, and lint behavior (Briefs 03 to 05)
- Any HTTP transport of its own (reuse report_agent's)
- Reading the site's guidelines file at runtime (the rules are distilled into code)

#### Brief 03: recon-pass

Goal: A recon call returns, in seconds and for one cheap dispatch, a structured read of a project: what it looks like, what shape the dive should take, what the origin candidates are, and what is missing. It reads the stored baseline profile, not the repo, which is what makes it fast.

Inputs: Brief 01's store helpers; Brief 02's prompt builder; `worklog/profile.py` (the `project_profiles` row, `profile_md`, `coverage_json`, and `_coverage_sentence`); `worklog/query.py` `project` for headline counts; `worklog/report_agent.py` `_dispatch`, `_cache_key`, `_cache_get`, `_cache_put`.

Outputs:
- A `recon(conn, slug, ...)` returning a structured result: visibility guess, one-line positioning, proposed section outline, origin candidates found, stack seen, notable recent activity, and an explicit gaps list.
- The gaps list names a missing origin seed outright, so the operator is told "no origin on file" rather than handed an invented one.
- The dispatch is fronted by `report_cache` with `kind="recon"`, so a repeat recon over an unchanged profile makes zero api-router calls.
- Same never-raises contract as `report_agent`: an unconfigured or unreachable router yields the deterministic half of the recon (profile facts, coverage, headline counts) and no prose, never an exception.
- A `deep_dives` row of `kind="recon"` recording what was returned.

Acceptance:
- [ ] Recon on a project with a stored profile returns a populated outline and stack list
- [ ] Recon on a project with no seed lists the missing origin story in its gaps
- [ ] Recon with an unreachable router returns the deterministic fields and raises nothing
- [ ] A second identical recon makes no api-router call
- [ ] Recon does not call `report.build_slice`
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: The point of recon is that it costs almost nothing, so the operator can fire it at a project speculatively and then decide whether to spend a draft on it. Building it over `build_slice` would defeat that: the slice assembles docs, commits, tickets, PRs, and the evolution diffs, and for a single-project selection it is allowed to pull the full 131072-char pool. The baseline profile already distilled that once, at harvest time, behind a fingerprint gate. Recon is the consumer that profile was built for. Recording the recon as a dive row means the draft brief can reference it by id rather than recompute it.

OOS:
- Corpus assembly of any kind (Brief 04 owns)
- Lint (Brief 05 owns)
- Any UI rendering of the recon card (Plan C owns)
- Seed authoring (Plan B and Plan C own)

#### Brief 04: draft-and-revise

Goal: A draft call turns one project's full corpus plus its recon, seed, params, and steer into a deep dive; a revise call turns an existing draft plus a new steer into the next version without touching the corpus at all, so "make it shorter" is one cheap dispatch rather than a full regeneration.

Inputs: Briefs 01 to 03; `worklog/report.py` `build_slice` (single-project selection, `mirrors_root`); `worklog/report_agent.py` `_build_project_corpus`, `_scaled_project_budget` (the ticket-49 cost model that already hands a single-project selection the whole pool), `_cache_key` / `_cache_get` / `_cache_put`, and the `progress` callback convention.

Outputs:
- A `draft(conn, slug, params, steer, recon_id=None, since=None, until=None, ...)` that builds a single-project slice, assembles the user content (seed first, then recon, then the budget-bounded corpus), dispatches once on the smart tier, and writes a `kind="draft"` dive row.
- A `revise(conn, dive_id, steer, params_overrides=None, ...)` whose user content is the previous dive's markdown plus the new steer and nothing else, writing a `kind="revision"` row with `parent_id` set.
- Both dispatches fronted by `report_cache`; because the steer and params ride inside the hashed content, a changed steer is automatically a miss and an unchanged one is free.
- A `progress` callback fired at each stage, matching the signature `report_agent.generate_report` already uses.
- The seed's `origin_note` is passed through verbatim and the prompt states it is the only admissible origin.

Acceptance:
- [ ] A draft for a single project consumes the full single-project char budget, not the 8000 floor
- [ ] A draft with a seed reproduces the seeded origin and invents no other
- [ ] A draft with no seed produces a dive whose origin section says the origin is not on file rather than inventing one
- [ ] A revise call makes no call to `build_slice`
- [ ] Re-running an identical draft makes zero api-router calls
- [ ] An unreachable router leaves the run without prose and raises nothing
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: Revise is deliberately corpus-free. The steering loop is where the operator will actually live, and it has to be cheap enough to run five times in a row without thinking about it; rebuilding a 32k-token corpus to shorten a paragraph is the failure mode this design exists to avoid. The seed goes at the top of the user content, ahead of the corpus, for the same reason the profile does in `report_agent._build_map_content`: the header is sized out of the budget so it survives corpus truncation. The "origin not on file" behavior is a feature, not a degradation - it is what makes the guidelines' no-invented-origins rule enforceable rather than aspirational, and it is the prompt that gets the operator to write the seed.

OOS:
- Lint and repair (Brief 05 owns)
- MDX frontmatter (Brief 06 owns)
- Writing anything to a file (Plan D owns)
- Multi-project or portfolio dives

#### Brief 05: lint-gate

Goal: Every generated dive is checked against the site's mechanical rules by pure Python before an operator ever sees it, and a failing dive gets exactly one automatic repair attempt with the violations quoted back at the model. The rules stop being a checklist someone remembers and become a gate.

Inputs: Brief 04's draft and revise outputs; `throughlinetech/docs/CONTENT_GUIDELINES.md` (the no-em-dash rule, the ZRT rule, the no-fabricated-specifics rule, the required sections, the private-project stripping rule); `worklog/report_agent.py` for the banned-word list.

Outputs:
- A `lint(markdown, params, facts)` returning structured violations, each with a severity and the offending text: em-dash or en-dash present (fail), `ZRT` case-insensitive (fail), banned marketing words (fail), missing `## Throughline` or `## Current Status` (fail), a private-visibility dive naming a language, framework, or repo count (fail), and a digit-bearing claim whose value appears nowhere in the corpus or the deterministic facts (warn).
- One repair dispatch on any fail, with the specific violations quoted, and a re-lint of the repaired text.
- Residual violations after repair are stored in `lint_json` on the dive row and returned to the caller; they are never silently dropped and never block the row from being written.

Acceptance:
- [ ] An em-dash anywhere in a draft is a fail
- [ ] A dive naming ZRT is a fail
- [ ] A dive missing the Throughline section is a fail
- [ ] A private-visibility dive naming a framework is a fail
- [ ] A number not present in the corpus is a warn, not a fail
- [ ] A failing draft triggers exactly one repair dispatch, never a loop
- [ ] Residual violations are persisted on the dive row and surfaced to the caller
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: This is the deep dive's version of the report agent's central invariant. There, every hard number is rendered deterministically because a model cannot be trusted to carry one; here, every mechanical rule is checked deterministically because a model cannot be trusted to remember one across 1500 words. The em-dash rule is the proof case: it is unambiguous, it is stated three times across the guidelines and the rewrite prompt, and it still gets violated, because instruction-following degrades over long generations in a way a regex does not. Repair is capped at one attempt on purpose - the rework-cap reasoning from the build pipeline applies, and a second failure is information for the operator, not a reason to keep spending tokens.

OOS:
- Frontmatter validation (Brief 06 owns)
- Blocking or auto-rejecting a dive (violations are surfaced, the row is always written)
- Rewriting the guidelines themselves
- Any repair loop deeper than one attempt

#### Brief 06: mdx-render

Goal: A dive can be emitted either as plain markdown or as an MDX file that drops straight into the site's content tree with valid frontmatter, so the export path in Plan D has nothing left to decide.

Inputs: Brief 05's linted markdown; `throughlinetech/src/content/pages/deep-dives/johnny-solarseed.mdx` and `tradetrack2.mdx` for the exact frontmatter shape (title, description, section, nav_title, nav_order, template, draft, date_created, date_updated) and the `Callout` import convention; the existing dive files as the source of allocated `nav_order` values.

Outputs:
- A renderer producing `markdown` (no frontmatter) and, when `format=mdx`, `mdx` (frontmatter plus body), both stored on the dive row.
- Frontmatter fields derived deterministically: `title` and `description` from the dive, `section: "Project Deep Dives"`, `template: "longform"`, `date_created` preserved from an existing dive for the slug when one is supplied and `date_updated` set to now.
- A `nav_order` collision check against a supplied list of already-allocated orders, surfaced as a lint violation rather than a silent duplicate.
- Frontmatter is emitted as valid YAML and parses back to the fields that went in.

Acceptance:
- [ ] `format=md` produces markdown with no frontmatter block
- [ ] `format=mdx` produces frontmatter that parses as YAML with every required field present
- [ ] A `nav_order` colliding with an existing dive is reported as a violation
- [ ] `date_created` is preserved when an existing dive's value is supplied, and `date_updated` is set to the run date
- [ ] The rendered MDX contains no em-dashes
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: Rendering lives in the engine rather than in the CLI or the web layer so that all three consumers emit byte-identical files and there is one place where the site's frontmatter contract is encoded. The `nav_order` check is a lint violation rather than an auto-assignment because ordering on the site is an editorial decision, and silently picking the next free integer would quietly reorder the page for an operator who was not asked.

OOS:
- Writing the file to disk or diffing it (Plan D owns)
- Rendering the dive in a browser (Plan C owns)
- Astro component usage beyond the existing `Callout` import
- Automatic nav_order assignment

#### Brief 07: cli-deep-dive-verb

Goal: The whole feature is usable from a shell on the hub or a dev machine: recon a project, draft it with knobs, revise it with a steer, and write or read a seed, all through the existing `python -m worklog.cli` surface.

Inputs: Briefs 01 to 06; `worklog/cli.py` end to end (the `--db` top-level option convention, the subparser layout, the `--json` flag on every query verb, the `_table` ASCII renderer, the `_emit_narration` degradation message pattern).

Outputs:
- A `deep-dive` subcommand: `--recon`, `--length`, `--register`, `--stack`, `--audience`, `--emphasis`, `--steer`, `--format`, `--since`, `--until`, `--no-cache`, `--json`.
- A `deep-dive <slug> --revise <id> --steer TEXT` path that revises an existing dive by row id.
- A `deep-dive seed <slug> --origin TEXT --visibility VALUE [--must-include TEXT] [--must-avoid TEXT]` path, and a read path that prints the current seed.
- Recon prints as an ASCII table or a card; a draft prints the markdown to stdout; lint violations print to stderr so stdout stays pipeable.
- Every progress message from the engine prints to stderr as it arrives.

Acceptance:
- [ ] `deep-dive <slug> --recon` prints a recon and stores a recon row
- [ ] `deep-dive <slug> --length short --steer "..."` prints a dive and stores a draft row
- [ ] `deep-dive <slug> --revise <id> --steer "..."` stores a revision whose parent_id is the draft
- [ ] `deep-dive seed <slug> --origin "..."` round-trips through the read path
- [ ] Lint violations appear on stderr and the markdown alone appears on stdout
- [ ] An unreachable api-router prints a degradation note and exits non-zero without a traceback
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: stdout carries only the artifact so `worklog deep-dive solarseed > dive.md` does the obvious thing; everything else, including lint output and progress, goes to stderr, which is the same split `cli.py` already uses for its staleness warning and its narration-unavailable note. The CLI has no `report` verb today, so this is the first generation verb on that surface; it does not need to grow one, and adding it is out of scope here.

OOS:
- A `report` CLI verb
- Writing files to a target repo (Plan D owns)
- Any HTTP endpoint (Plan C owns)
- Interactive prompting or a REPL loop

## Plan B: Site content and origin seeds

### Goal

After this plan, a deep-dive run for a project can see what the site already says about that project, and every project that already has a published deep dive starts with its real origin story on file. The recon pass stops reporting a missing origin for the 23 projects whose origin you already wrote down.

### Briefs

| # | Slug | Intent | Deps | Files |
|---|------|--------|------|-------|
| 08 | site-content-corpus-map | Map site content files back to the worklog projects they describe | - | worklog.toml, worklog/report.py, worklog/deep_dive.py, tests/test_deep_dive.py |
| 09 | seed-backfill-from-dives | One-time backfill of origin seeds from the existing deep dives | 08 | worklog/deep_dive.py, tests/test_deep_dive.py |

### Briefs - detail

#### Brief 08: site-content-corpus-map

Goal: A deep-dive run for `solarseed` can read `deep-dives/johnny-solarseed.mdx` and `projects/johnny-solarseed.json`, which today are attributed to the `throughlinetech-site` project and are therefore invisible to it. The site's own prose becomes prior art the generator reads instead of prose it competes with.

Inputs: `worklog.toml` (the `[[projects]]` seed-data resolver and the `[groups]` block, for the mapping idiom and the do-not-re-derive-seed-data rule); `worklog/report.py` `build_slice` and its `repo_files` ranking; the site content tree at `throughlinetech/src/content/` (`pages/deep-dives/*.mdx`, `projects/*.json`, `cases/*.json`); `worklog/query.py` `resolve_projects`.

Outputs:
- A `[site_content]` block in `worklog.toml` mapping a worklog `project_slug` to the site files that describe it: its deep-dive mdx, its project card json, and any case json.
- A loader in `worklog/deep_dive.py` that pulls those files out of `repo_files` by path (they are already harvested under the `throughlinetech` repo) and hands them to recon and draft as a distinct, labelled corpus section: prior art, not source truth.
- Prompt text stating that the site content is the current published framing and the voice reference, and that a rewrite may contradict it only where the newer corpus shows it is out of date.
- A recon field reporting whether a published dive already exists for the project and when it was last updated.

Acceptance:
- [ ] A deep-dive run for a mapped project receives its existing site mdx in the corpus
- [ ] A deep-dive run for an unmapped project runs normally with no site content and no error
- [ ] Site content is labelled distinctly from the git corpus in the assembled user content
- [ ] Recon reports the existence and date of a published dive when one is mapped
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: The mapping goes in `worklog.toml` rather than being derived by slug-matching because the slugs genuinely do not line up: the worklog project is `solarseed`, the site page is `johnny-solarseed`, the worklog project is `hackathon-bikeparking`, the site page is `securish-bike-parking`, and the site's `cases/*.json` are finer-grained than any worklog project. This is seed data of exactly the kind the repo already keeps in `worklog.toml` and explicitly refuses to re-derive. Labelling site content as prior art rather than folding it into the doc corpus matters: an unlabelled existing dive would be treated as ground truth about the code, and the generator would happily reproduce a claim the repo has since outgrown.

OOS:
- Backfilling seeds from that content (Brief 09 owns)
- Writing anything back into the site repo (Plan D owns)
- Mapping the site's `posts/` or `timeline/` content
- Re-deriving the repo-to-project map

#### Brief 09: seed-backfill-from-dives

Goal: The origin stories already written across 23 published deep dives land in `deep_dive_seeds`, so the generator starts from real origins on day one instead of asking the operator to retype what the site already says.

Inputs: Brief 08's site-content loader; the 23 files under `throughlinetech/src/content/pages/deep-dives/`; `throughlinetech/docs/CONTENT_GUIDELINES.md`, whose "Origin stories should be real" section names four of them outright; Brief 01's seed store helpers.

Outputs:
- A backfill routine that, for each mapped project with a published dive, extracts the origin section and the visibility class and writes a `deep_dive_seeds` row, leaving `origin_note` as the extracted human prose.
- Visibility inferred from the published dive's own framing (a dive saying "Private, active, and something I use every day" is `private-active`; one saying "In the backlog, but actively designed" is `backlog`), with anything ambiguous left unset rather than guessed.
- The routine is idempotent and never overwrites a seed whose `updated_utc` is newer than the backfill, so a hand-edited seed survives a re-run.
- A summary of what was seeded, what was skipped, and which mapped projects have a dive but no extractable origin.

Acceptance:
- [ ] Running the backfill populates a seed for every mapped project with a published dive
- [ ] The solarseed seed contains the cabin-quote origin, taken from the published dive
- [ ] A project whose published dive has no clear origin section is reported, not guessed at
- [ ] Re-running the backfill does not overwrite a hand-edited seed
- [ ] A project with an ambiguous visibility framing is left unset rather than assigned
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: The seed is the one artifact in this operation that is never model-written, which is why the backfill extracts prose rather than summarizing it. An extracted origin that reads a little raw is correct; a smoothed one is a fabrication with extra steps. Leaving ambiguous visibility unset rather than guessing follows the same logic as the recon pass reporting a missing origin: an unset field prompts the operator to decide, and a wrong guess produces a private project's architecture on a public page.

OOS:
- Generating any origin story
- Editing the published dives
- Seeding projects with no published dive (the operator writes those by hand)
- Any schema change (Brief 01 owns the tables)

## Plan C: Web surface

### Goal

After this plan, the whole loop runs in the browser at worklog.example.com: pick a project, see the recon card, turn the knobs, type a steer, generate, watch the progress, read the dive, see what lint caught, compare it against the currently published version, and download it. Generation is a job with polling, exactly as report generation already is.

### Briefs

| # | Slug | Intent | Deps | Files |
|---|------|--------|------|-------|
| 10 | deep-dive-endpoints | Recon, draft, revise, and seed over HTTP as job and poll | - | worklog/web.py, tests/test_web.py |
| 11 | deep-dive-spa-page | The picker, knobs, steer box, progress, and rendered dive | 10 | worklog/static/js/pages/deepdive.js (new), worklog/static/js/api.js, worklog/static/js/router.js, worklog/static/js/main.js |
| 12 | staleness-and-history | Version history, staleness against the current corpus, and a diff against the published dive | 11 | worklog/static/js/pages/deepdive.js, worklog/web.py |

### Briefs - detail

#### Brief 10: deep-dive-endpoints

Goal: Every engine function is reachable over HTTP behind the existing auth gate, with the long ones backgrounded as pollable jobs so a two-minute draft cannot time out at the Cloudflare tunnel.

Inputs: `worklog/web.py` end to end, especially `_REPORT_JOBS`, `_run_report_job`, `api_report`, `api_report_status` (the job and poll pattern, the worker-thread-owns-its-own-connection rule, the synchronous-validation-before-spawn rule), `AuthMiddleware` (every new route is gated automatically), and the ValueError-to-400 handler; Plan A's public functions.

Outputs:
- `POST /api/deep-dive/recon` and `POST /api/deep-dive` and `POST /api/deep-dive/{id}/revise`, each validating its selection synchronously (an unknown slug is an immediate 400, never a deferred job error) and returning `{job_id, status}`.
- `GET /api/deep-dive/job/{job_id}` returning `{status, progress, result, detail}`, mirroring the report poll shape.
- `GET /api/deep-dive/{slug}` returning the latest dive, its lint result, its staleness, and its version history.
- `PUT /api/deep-dive/seed/{slug}` and `GET /api/deep-dive/seed/{slug}`.
- Each worker thread opens and closes its own connection and passes it to the engine so the response cache is live from the web path, as `_run_report_job` already does.

Acceptance:
- [ ] An unknown project slug is a 400 before any thread is spawned
- [ ] A recon job completes and its result is retrievable by polling
- [ ] A draft job reports progress messages while it runs
- [ ] A revise job returns a new dive whose parent is the draft
- [ ] A seed round-trips through PUT and GET
- [ ] An engine failure inside a worker thread becomes a pollable error status, not a hung job
- [ ] Every new route is unreachable without a session cookie
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: Recon is fast enough to have been synchronous, but it goes through the same job and poll path as the other two so the SPA has one code path to write and one to maintain. The in-process job dict is fine for the same reason it is fine for reports: the hub runs a single uvicorn worker, and a multi-worker deployment would need a shared store, which is called out rather than built.

OOS:
- Any UI (Brief 11 owns)
- Writing files to a repo (Plan D owns)
- A job store that survives a process restart
- Rate limiting on generation

#### Brief 11: deep-dive-spa-page

Goal: A Deep Dive page in the SPA where the whole steering loop happens without a shell: recon, read, adjust, steer, generate, read again.

Inputs: `worklog/static/js/pages/report.js` end to end (the picker, the poll loop, the progress list, the markdown render, the download button, the cleanup return); `worklog/static/js/filters.js` (`selectControl`, `buttonGroup`); `worklog/static/js/api.js`; `worklog/static/js/router.js` and `main.js` for route and nav registration; `worklog/static/js/markdown.js`.

Outputs:
- `pages/deepdive.js`: a project picker over `/api/projects`, a Recon button, a recon card rendering the outline, stack, origin candidates, and gaps, a knob row for length, register, stack, audience, and format, an emphasis field, a steer textarea, a Generate button, a progress list, the rendered dive, a lint panel, and Download `.md` / `.mdx` buttons.
- A Revise control on a rendered dive: a steer box plus a Revise button that starts a revision job against the displayed dive id.
- A seed editor: the current origin note, visibility, must-include, and must-avoid, saved through the seed endpoint, with the recon card linking to it when the origin is missing.
- `api.js` methods for each new endpoint; a `#/deep-dive` route and a nav entry.

Acceptance:
- [ ] Recon renders a card and the card names the missing origin when there is no seed
- [ ] Generate starts a job, streams progress, and renders the resulting dive
- [ ] Revise on a rendered dive produces a new version without re-running recon
- [ ] Lint violations are visible on the rendered dive
- [ ] Download produces a `.md` and, when the format is mdx, a `.mdx`
- [ ] Saving a seed and re-running recon shows the seeded origin
- [ ] Navigating away cancels the poll interval
- [ ] The page renders correctly in both light and dark themes

Notes: The page is a near-copy of the report page's mechanics on purpose. The poll loop, the in-flight guard, the cleanup return that clears the interval, and the theme-aware rendering are all solved problems in `report.js`, and diverging from them would mean re-solving them badly. The one genuinely new interaction is the revise loop, which is why the steer box lives on the rendered dive rather than only in the filter row: revision is a response to reading, not a parameter you set up front.

OOS:
- Charts (a deep dive has no numbers to chart)
- Editing the dive text in the browser
- Publishing to the site (Plan D owns)
- Bulk generation across projects

#### Brief 12: staleness-and-history

Goal: The page tells the operator when a published dive has fallen behind the code, and shows what a regenerated dive would change, so a rewrite is a reviewed diff rather than a blind overwrite.

Inputs: Brief 01's staleness helper and version-history store functions; Brief 08's site-content loader (the published dive text); Brief 11's page.

Outputs:
- A staleness banner on the Deep Dive page reporting that the published dive predates the current corpus, and what has landed since (commits, releases, and completed tickets in the interval).
- A version-history list for the project: every dive row with its kind, date, params, steer, and prompt version, each selectable for display.
- A side-by-side or unified diff between the newly generated dive and the currently published site mdx.

Acceptance:
- [ ] A project whose corpus fingerprint has changed since its published dive shows the staleness banner
- [ ] The banner names what has landed since that dive was written
- [ ] The version history lists every dive for the project with its steer and params
- [ ] Selecting an older version renders it
- [ ] The diff against the published mdx renders and is readable in both themes
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: Staleness is the argument for storing dives in the database rather than only as files. A file on disk cannot tell you it was written against a corpus that has since moved, and the fingerprint copied onto the dive row at write time is exactly the token that can. The diff is what makes regeneration safe to run casually: the operator is reviewing a change to a published page, not accepting a black box.

OOS:
- Writing the diff result anywhere (Plan D owns)
- Automatic regeneration on staleness
- Notifying on staleness
- Three-way merge of a hand-edited published dive

## Plan D: Export to the site repo

### Goal

After this plan, a generated dive can be written into the throughlinetech working tree from a machine that has it checked out, as a reviewed diff against the currently published file, with a dated archive copy kept alongside so no version is lost.

### Briefs

| # | Slug | Intent | Deps | Files |
|---|------|--------|------|-------|
| 13 | export-to-site-repo | Write the dive as MDX into the site tree, behind a diff and an explicit force | - | worklog/cli.py, worklog/deep_dive.py, tests/test_cli.py |

### Briefs - detail

#### Brief 13: export-to-site-repo

Goal: `worklog deep-dive solarseed --mdx --out ../throughlinetech/src/content/pages/deep-dives/johnny-solarseed.mdx` prints the diff against the existing published file and refuses to overwrite it without `--force`, and keeps a dated copy so a regeneration never destroys the version it replaced.

Inputs: Brief 06's MDX renderer; Brief 07's CLI subcommand; `AGENTS.md` on the hub's read-only, mirror-only relationship to the dev machines; the site content tree layout.

Outputs:
- An `--out PATH` flag on the `deep-dive` verb that renders MDX to a file.
- When the target exists, a unified diff printed to stdout and a non-zero exit unless `--force` is given.
- A dated archive copy written alongside as `deep-dive-YYYY-MM-DD.md` in the target repo's `docs/`, so a superseded version is recoverable from the repo as well as the database.
- Documentation in `docs/WORKFLOW.md` stating plainly that the hub never writes to a dev machine's working tree, and that export is a dev-machine CLI action by design.

Acceptance:
- [ ] `--out` to a non-existent path writes valid MDX
- [ ] `--out` to an existing path prints a diff and exits non-zero without `--force`
- [ ] `--out --force` overwrites and still prints the diff it applied
- [ ] The dated archive copy is written and its name sorts chronologically
- [ ] No code path in this brief writes to a remote machine or pushes a commit
- [ ] `python3 -m py_compile` on the changed modules succeeds

Notes: The hub holds bare mirrors and reaches dev machines read-only over SSH with a dedicated key; it has no working tree to commit into, and granting it write access to a dev machine would be a far larger decision than this feature warrants. So export runs from the machine that has the site repo checked out, which is also the machine where the diff gets reviewed and the commit gets made. The date format is `YYYY-MM-DD` rather than `DD-MM-YYYY` for the obvious reason: the archive directory should sort itself.

OOS:
- Committing, pushing, or opening a pull request
- Any hub-side write to a dev machine
- Triggering an Astro build or a site deploy
- Auto-updating the site's `projects/*.json` card

## What done looks like

An operator sitting at worklog.example.com picks TradeTrack2 from the Deep Dive page, clicks Recon, and reads back in a few seconds what the hub thinks the project is, what sections a dive should have, what stack it saw, and a banner saying the published dive is nine weeks and 200 commits stale. They set length to medium, stack to explicit, type "lead with the lot-matching correctness problem" into the steer box, and click Generate. A minute later they have a dive that reads like they wrote it, with the real origin story that was already on the site, no em-dashes, no invented numbers, and a diff against the currently published page showing exactly what would change. They type "shorter, and cut the observability paragraph", click Revise, get a new version in fifteen seconds, and download the MDX. On the dev machine, `worklog deep-dive tradetrack2 --mdx --out ...` prints the same diff at the shell and writes the file. Nothing was retyped, nothing was invented, and every version of it is still in the database.