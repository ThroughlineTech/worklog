"""Brief 02 - deep-dive engine: four-layer system-prompt assembly (worklog/deep_dive.py).

Proves the acceptance criteria: exactly one visibility block per visibility value, the
private-active stack strip, length -> word range + distinct max_tokens, stack explicit vs hidden,
the steer riding last after the subordination clause, and PROMPT_VERSION riding into the output
(and being bumpable). No network, no DB - the module is pure string assembly.
"""

import json
import urllib.error

from worklog import db as dbmod
from worklog import deep_dive
from worklog import report as reportmod
from worklog import report_agent
from worklog import store
from worklog.deep_dive import build_system_prompt, draft, make_params, max_tokens_for, recon, revise


_VIS_MARKERS = {
    "public-live": "[visibility: public-live]",
    "public-prototype": "[visibility: public-prototype]",
    "private-active": "[visibility: private-active]",
    "backlog": "[visibility: backlog]",
}


# ------------------------------------------------------------------ params + defaults


def test_defaults_are_medium_balanced_public_live():
    p = make_params()
    assert p.length == "medium"
    assert p.register == "balanced"
    assert p.visibility == "public-live"
    prompt = build_system_prompt(p)
    assert "[visibility: public-live]" in prompt
    assert "600 to 900 words" in prompt


def test_make_params_fills_defaults_from_partial_kwargs():
    p = make_params(length="short", steer="hi")
    assert p.length == "short"      # provided
    assert p.steer == "hi"          # provided
    assert p.register == "balanced" # filled
    assert p.visibility == "public-live"
    assert p.stack == "inline"
    assert p.audience == "client"
    assert p.format == "md"


def test_make_params_rejects_unknown_field():
    try:
        make_params(bogus=1)
    except TypeError as e:
        assert "bogus" in str(e)
    else:
        raise AssertionError("expected TypeError for unknown param")


def test_params_are_json_serializable():
    p = make_params(steer="lead with the origin", emphasis="velocity")
    d = p.to_dict()
    s = json.dumps(d)                       # must not raise
    back = json.loads(s)
    assert back["visibility"] == "public-live"
    assert back["emphasis"] == "velocity"
    assert set(back) == {
        "length", "register", "visibility", "stack", "audience", "emphasis", "format", "steer",
    }


def test_build_system_prompt_accepts_a_dict():
    prompt = build_system_prompt({"visibility": "backlog"})
    assert "[visibility: backlog]" in prompt


# -------------------------------------------------------- AC: exactly one visibility block


def test_each_visibility_produces_exactly_one_block_and_no_other():
    for vis, marker in _VIS_MARKERS.items():
        prompt = build_system_prompt(make_params(visibility=vis))
        assert marker in prompt, f"{vis}: own marker missing"
        assert prompt.count(marker) == 1, f"{vis}: marker appears more than once"
        for other_vis, other_marker in _VIS_MARKERS.items():
            if other_vis != vis:
                assert other_marker not in prompt, f"{vis}: leaked {other_vis} marker"


def test_unknown_visibility_falls_back_to_a_single_public_live_block():
    prompt = build_system_prompt(make_params(visibility="nonsense"))
    assert prompt.count("[visibility:") == 1
    assert "[visibility: public-live]" in prompt


# -------------------------------------------------- AC: private-active strips the stack


def test_private_active_omits_stack_details():
    prompt = build_system_prompt(make_params(visibility="private-active", stack="hidden"))
    for word in ("languages", "frameworks", "repo counts", "platform targets"):
        assert word in prompt, f"private-active must instruct omitting {word!r}"
    assert "Private, active, and something I use every day" in prompt
    # Those four words / the omission instruction appear ONLY under private-active: the other
    # three visibilities (same non-explicit stack) carry none of them.
    for vis in ("public-live", "public-prototype", "backlog"):
        other = build_system_prompt(make_params(visibility=vis, stack="hidden"))
        for word in ("languages", "frameworks", "repo counts", "platform targets"):
            assert word not in other, f"{vis} unexpectedly mentions {word!r}"


def test_private_active_suppresses_stack_even_when_stack_explicit():
    # Robustness: the visibility branch wins - an explicit stack request cannot leak a stack from
    # a private project.
    prompt = build_system_prompt(make_params(visibility="private-active", stack="explicit"))
    assert "Stack line" not in prompt
    for word in ("frameworks", "platform targets"):
        assert word in prompt  # only the omission instruction, not an explicit stack


# ------------------------------------ AC: length -> word range + distinct max_tokens


def test_each_length_maps_to_word_range_and_distinct_max_tokens():
    ranges = {
        "short": "350 to 500 words",
        "medium": "600 to 900 words",
        "long": "1200 to 1800 words",
    }
    for length, word_range in ranges.items():
        prompt = build_system_prompt(make_params(length=length))
        assert word_range in prompt, f"{length}: word range {word_range!r} missing"
    tokens = [max_tokens_for(make_params(length=length)) for length in ranges]
    assert len(set(tokens)) == 3, f"max_tokens not distinct across lengths: {tokens}"


# ------------------------------------------- AC: stack explicit produces, hidden produces none


def test_stack_explicit_produces_instruction_hidden_produces_none():
    explicit = build_system_prompt(make_params(stack="explicit"))
    hidden = build_system_prompt(make_params(stack="hidden"))
    assert "Stack line" in explicit
    assert "Stack line" not in hidden


# --------------------------------------- AC: steer is last, after the subordination clause


def test_steer_is_last_and_subordination_precedes_it():
    steer_text = "Lead with the Welches solar quote and keep it tight."
    prompt = build_system_prompt(make_params(steer=steer_text))
    assert "[subordination]" in prompt
    assert prompt.index("[subordination]") < prompt.index(steer_text)
    # steer text is the final content of the whole prompt.
    assert prompt.rstrip().endswith(steer_text)


def test_empty_steer_emits_a_neutral_placeholder():
    prompt = build_system_prompt(make_params())
    assert "[steer]" in prompt
    assert "no additional steer" in prompt


def test_layers_are_in_order():
    prompt = build_system_prompt(make_params(steer="ZZZ_STEER_ZZZ"))
    i_base = prompt.index("[base]")
    i_vis = prompt.index("[visibility:")
    i_shape = prompt.index("[shape]")
    i_steer = prompt.index("[steer]")
    assert i_base < i_vis < i_shape < i_steer


# ----------------------------------------------- AC: PROMPT_VERSION rides in and is bumpable


def test_prompt_version_is_in_output_and_bumpable(monkeypatch):
    p = make_params()
    prompt = build_system_prompt(p)
    assert deep_dive.PROMPT_VERSION in prompt
    assert f"[deep-dive prompt {deep_dive.PROMPT_VERSION}]" in prompt
    monkeypatch.setattr(deep_dive, "PROMPT_VERSION", "dd-test-999")
    bumped = build_system_prompt(p)
    assert "dd-test-999" in bumped
    assert bumped != prompt


# ----------------------------------------------------- BASE honesty rules are present


def test_base_carries_honesty_rules_and_banned_words():
    prompt = build_system_prompt(make_params())
    assert "Portland, Oregon" in prompt
    assert "## Throughline" in prompt
    assert "## Current Status" in prompt
    assert "em-dashes" in prompt
    assert "ZRT" in prompt
    # banned-word list lifted from report_agent + the AI-hype bans added for the site guidelines.
    for banned in ("cutting-edge", "seamless", "synergy", "groundbreaking", "the future of"):
        assert banned in prompt
    assert "REFUSE" in prompt  # the subordination clause tells the model to refuse in prose


def test_no_em_dash_in_assembled_prompt():
    # The site's number-one rule, and this module's own discipline: never emit an em-dash. The
    # dash chars are referenced by escape so this test file itself stays pure ASCII.
    prompt = build_system_prompt(make_params(visibility="private-active", steer="anything"))
    assert chr(0x2014) not in prompt   # em-dash
    assert chr(0x2013) not in prompt   # en-dash


# =========================================================== brief 03: recon-pass (recon())
# Fixture built directly via SQL in the style of tests/test_profile.py: apply migrations, hand-
# insert projects/repos/repo_files/commits and (optionally) a stored project_profiles + a
# deep_dive_seeds row. The api-router is exercised with an injected fake `fetch` (like
# tests/test_report_agent.py / tests/test_profile.py) so no network is ever touched; the never-
# raises and cache-hit acceptances are asserted by call count.

_PROFILE_MD = (
    "## Project Alpha - baseline profile\n"
    "\n"
    "- **Languages:** Python (12), JavaScript (3)\n"
    "- **Tickets:** 1; **Pull requests:** 0\n"
    "\n"
    "Alpha is a developer-tooling CLI with a small web API.\n"
    "\n"
    "_Profile built with README, docs, and manifests (file source: mirror)._"
)

_COVERAGE = {
    "readme_found": True,
    "docs_count": 1,
    "manifests_found": ["requirements.txt"],
    "commit_bodies": True,
    "file_source": "mirror",
}


def _messages_reply(text):
    """A minimal Anthropic Messages-API response envelope (same as tests/test_report_agent.py)."""
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def _counting_fetch(calls, text="Alpha is a solo developer-tooling CLI; lead the dive with origin."):
    def fake_fetch(url, body, headers, timeout):
        calls.append(body)
        return _messages_reply(text)
    return fake_fetch


def _raising_fetch(calls):
    def fake_fetch(url, body, headers, timeout):
        calls.append(body)
        raise urllib.error.URLError("router down")
    return fake_fetch


def _db(tmp_path):
    conn = dbmod.connect(tmp_path / "recon.db")
    dbmod.apply_migrations(conn)
    return conn


def _seed(conn, slug="pA", *, with_profile=True, with_seed=True,
          seed_visibility="public-live",
          origin_note="Started as a scratch tool for my own workflow.", prs=0):
    conn.execute(
        "INSERT OR IGNORE INTO authors(email, canonical_name, is_primary) VALUES ('dan@x','Dan',1)"
    )
    conn.execute(
        "INSERT INTO projects(project_slug, display_name, domain, status) VALUES (?,?,?,?)",
        (slug, "Project Alpha", "tooling", "active"),
    )
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, primary_language, canonical_name, "
        "github_full_name, remote_url, is_excluded) VALUES "
        "('r_a', ?, 'Python', 'dan/alpha', 'dan/alpha', 'https://github.com/dan/alpha', 0)",
        (slug,),
    )
    # An EXCLUDED repo whose language must never surface in the stack.
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, primary_language, canonical_name, is_excluded) "
        "VALUES ('r_ex', ?, 'COBOL', 'dan/alpha-fork', 1)",
        (slug,),
    )
    conn.executemany(
        "INSERT INTO repo_files(repo_id, path, blob_sha, lang, content, is_doc) VALUES "
        "(?,?,?,?,?,?)",
        [
            ("r_a", "README.md", "s1", "Markdown", "Alpha readme", 1),
            ("r_a", "app.py", "s2", "Python", "print(1)", 0),
        ],
    )
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, authored_utc, authored_date_local, "
        "body, is_merge) VALUES "
        "('c1','r_a','dan@x','2026-03-05T00:00:00+00:00','2026-03-05','real body',0)"
    )
    if with_profile:
        conn.execute(
            "INSERT INTO project_profiles(project_slug, generated_utc, corpus_fingerprint, "
            "profile_md, sources_json, coverage_json) VALUES (?,?,?,?,?,?)",
            (slug, "2026-03-06T00:00:00+00:00", "fp-x", _PROFILE_MD,
             json.dumps(["README.md"]), json.dumps(_COVERAGE)),
        )
    if with_seed:
        conn.execute(
            "INSERT INTO deep_dive_seeds(project_slug, visibility, origin_note, must_include, "
            "must_avoid, updated_utc) VALUES (?,?,?,?,?,?)",
            (slug, seed_visibility, origin_note, None, None, "2026-03-06T00:00:00+00:00"),
        )
    for i in range(prs):
        conn.execute(
            "INSERT INTO github_prs(id, repo_id, number, title, state) VALUES (?,?,?,?,?)",
            (f"pr{i}", "r_a", i, f"PR {i}", "merged"),
        )
    conn.commit()


def _dive_count(conn, slug="pA"):
    return conn.execute(
        "SELECT COUNT(*) FROM deep_dives WHERE project_slug=? AND kind='recon'", (slug,)
    ).fetchone()[0]


# --------------------------- AC1: profile -> populated outline + non-empty stack


def test_recon_with_profile_populates_outline_and_stack(tmp_path):
    conn = _db(tmp_path)
    _seed(conn, prs=2)
    # No router configured (env_path points at a nonexistent file), so the deterministic half only.
    result = recon(conn, "pA", env_path=str(tmp_path / "none.env"))

    assert result["outline"], "outline must be populated"
    assert len(result["outline"]) >= 5
    titles = [s["title"] for s in result["outline"]]
    assert "Opening" in titles and "Current Status" in titles

    assert result["stack"], "stack must be non-empty when a profile exists"
    assert "Python" in result["stack"]          # from repos.primary_language + profile_md
    assert "JavaScript" in result["stack"]      # parsed from the profile_md Languages line
    assert "COBOL" not in result["stack"]       # excluded repo never contributes

    # Deterministic counts from query.project + a cheap PR read.
    assert result["counts"]["commits"] == 1
    assert result["counts"]["active_days"] == 1
    assert result["counts"]["tickets"] == 0
    assert result["counts"]["prs"] == 2
    assert result["profile_present"] is True
    assert result["coverage"]["file_source"] == "mirror"
    assert result["dive_id"] > 0
    conn.close()


# --------------------------- AC2: no seed -> a gap naming the missing origin


def test_recon_without_seed_flags_missing_origin(tmp_path):
    conn = _db(tmp_path)
    _seed(conn, with_seed=False, with_profile=False)
    result = recon(conn, "pA", env_path=str(tmp_path / "none.env"))

    assert any("origin" in g.lower() for g in result["gaps"]), result["gaps"]
    assert "no baseline profile" in result["gaps"]
    assert result["visibility_guess"] is None
    assert result["origin_candidates"] == []
    conn.close()


# --------------------------- AC3: unreachable / unconfigured router -> deterministic, no raise


def test_recon_unconfigured_router_returns_deterministic(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # No apirouter_url and a nonexistent env file -> the router never resolves; no dispatch.
    result = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    assert result["counts"]["commits"] == 1
    assert result["outline"]
    assert result["stack"]
    # positioning falls back to the profile_md's first prose line.
    assert result["positioning"].startswith("Alpha is a developer-tooling CLI")
    conn.close()


def test_recon_unreachable_router_does_not_raise(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    # A configured router whose fetch raises URLError: _dispatch swallows it, recon degrades.
    result = recon(conn, "pA", apirouter_url="http://x", fetch=_raising_fetch(calls))
    assert len(calls) == 1                      # it did attempt one dispatch
    assert result["counts"]["commits"] == 1     # deterministic half intact
    assert result["outline"] and result["stack"]
    assert result["positioning"].startswith("Alpha is a developer-tooling CLI")  # fell back
    assert _dive_count(conn) == 1               # the row is still written
    conn.close()


# --------------------------- AC4: a second identical recon is a cache hit (no api call)


def test_recon_second_call_hits_cache_no_api_call(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    fetch = _counting_fetch(calls)

    first = recon(conn, "pA", apirouter_url="http://x", fetch=fetch)
    assert len(calls) == 1                                  # one dispatch on the miss
    assert first["positioning"].startswith("Alpha is a solo developer-tooling CLI")

    second = recon(conn, "pA", apirouter_url="http://x", fetch=fetch)
    assert len(calls) == 1, "second identical recon must be a cache HIT (no api call)"
    assert second["positioning"] == first["positioning"]    # replayed verbatim

    # Both calls still write a deep_dives row; only the api call is cached.
    assert _dive_count(conn) == 2
    conn.close()


def test_recon_no_cache_flag_forces_a_fresh_dispatch(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    fetch = _counting_fetch(calls)
    recon(conn, "pA", apirouter_url="http://x", fetch=fetch)
    assert len(calls) == 1
    # no_cache skips the cache READ, so a second call dispatches again.
    recon(conn, "pA", apirouter_url="http://x", fetch=fetch, no_cache=True)
    assert len(calls) == 2
    conn.close()


# --------------------------- AC5: recon does NOT call report.build_slice


def test_recon_never_calls_build_slice(tmp_path, monkeypatch):
    conn = _db(tmp_path)
    _seed(conn)

    def _boom(*a, **k):
        raise AssertionError("recon must not call report.build_slice")

    monkeypatch.setattr(reportmod, "build_slice", _boom)
    result = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    assert result["dive_id"] > 0        # succeeded without touching build_slice
    assert result["outline"]
    conn.close()


# --------------------------- prose read + dive-row shape


def test_recon_prose_overrides_positioning_and_marks_narrated(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    result = recon(conn, "pA", apirouter_url="http://x",
                   fetch=_counting_fetch(calls, text="  A voice-first context engine.  "))
    assert result["positioning"] == "A voice-first context engine."   # stripped model text wins
    row = store.get_dive(conn, result["dive_id"])
    assert row["kind"] == "recon"
    assert row["narrated"] == 1
    assert row["prompt_version"] == deep_dive.PROMPT_VERSION
    # The stored markdown is the JSON result (reconstructable by id for brief 04).
    stored = json.loads(row["markdown"])
    assert stored["slug"] == "pA"
    assert stored["stack"] == result["stack"]
    assert "dive_id" not in stored                    # id is the row's own id
    conn.close()


def test_recon_unknown_slug_raises_valueerror(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    try:
        recon(conn, "nope", env_path=str(tmp_path / "none.env"))
    except ValueError as e:
        assert "nope" in str(e)
    else:
        raise AssertionError("expected ValueError for an unknown slug")
    conn.close()


def test_recon_visibility_guess_annotates_outline(tmp_path):
    conn = _db(tmp_path)
    _seed(conn, seed_visibility="private-active")
    result = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    assert result["visibility_guess"] == "private-active"
    what = next(s for s in result["outline"] if s["title"] == "What it does")
    assert "no architecture" in what["note"].lower()
    conn.close()


# =============================================================== brief 04: draft() + revise()
# Reuses the brief-03 _seed fixture (projects/repos/repo_files/commits/profile/seed) - it is
# already a real single-project corpus, so report.build_slice(projects=["pA"]) returns a populated
# project dict. The api-router is exercised with an injected fetch that captures
# body["messages"][0]["content"] (the Messages envelope, exactly as tests/test_report_agent.py),
# so no network is touched and the seed/recon/corpus assembly and the cache/never-raises
# acceptances are asserted directly off the dispatched user content and call counts.


def _capturing_fetch(captured, text="A deep dive about Project Alpha."):
    """Records each dispatched user content (messages[0].content) and replies with `text`."""
    def fake_fetch(url, body, headers, timeout):
        captured.append(body["messages"][0]["content"])
        return _messages_reply(text)
    return fake_fetch


def _draft_dive_count(conn, slug="pA"):
    return conn.execute(
        "SELECT COUNT(*) FROM deep_dives WHERE project_slug=? AND kind='draft'", (slug,)
    ).fetchone()[0]


# --------------------------- AC1: draft consumes the FULL single-project budget, not the floor


def test_draft_uses_full_single_project_budget_not_floor(tmp_path, monkeypatch):
    conn = _db(tmp_path)
    _seed(conn)
    captured_budget = {}
    scaled_ns = []
    real_corpus = report_agent._build_project_corpus
    real_scaled = report_agent._scaled_project_budget

    def spy_corpus(project, budget):
        captured_budget["budget"] = budget
        return real_corpus(project, budget)

    def spy_scaled(conn_, n):
        scaled_ns.append(n)
        return real_scaled(conn_, n)

    monkeypatch.setattr(report_agent, "_build_project_corpus", spy_corpus)
    monkeypatch.setattr(report_agent, "_scaled_project_budget", spy_scaled)

    draft(conn, "pA", make_params(), "keep it tight",
          apirouter_url="http://x", fetch=_capturing_fetch([]))

    # draft asked _scaled_project_budget for the SINGLE-project pool (n=1), not a portfolio split.
    assert scaled_ns == [1], scaled_ns
    # The budget handed to the corpus builder is that full pool (>> the 8000 floor), minus only a
    # small header carved out of it - never the flat 8000-char floor.
    assert captured_budget["budget"] > 8000
    assert real_scaled(conn, 1) > 100000                      # the single-project cap
    assert real_scaled(conn, 1) - captured_budget["budget"] < 5000  # only the header was removed
    conn.close()


# --------------------------- AC2: a draft WITH a seed reproduces the seeded origin verbatim


def test_draft_with_seed_reproduces_origin_and_forbids_others(tmp_path):
    conn = _db(tmp_path)
    _seed(conn, origin_note="Started as a scratch tool for my own workflow.")
    captured = []
    result = draft(conn, "pA", make_params(), "lead with the origin",
                   apirouter_url="http://x", fetch=_capturing_fetch(captured))
    assert len(captured) == 1
    content = captured[0]
    assert "Started as a scratch tool for my own workflow." in content  # verbatim seed origin
    assert "only admissible origin" in content.lower()                  # the honesty instruction
    assert result["kind"] == "draft"
    assert result["markdown"]
    conn.close()


# --------------------------- AC3: a draft with NO seed instructs "origin not on file, do not invent"


def test_draft_without_seed_instructs_no_invention(tmp_path):
    conn = _db(tmp_path)
    _seed(conn, with_seed=False)
    captured = []
    draft(conn, "pA", make_params(), "",
          apirouter_url="http://x", fetch=_capturing_fetch(captured))
    content = captured[0].lower()
    assert "no origin story is on file" in content   # the origin is not on file
    assert "do not invent" in content                # ... and the model must not invent one
    assert "not yet recorded" in content
    conn.close()


# --------------------------- AC4: revise makes NO call to build_slice


def test_revise_makes_no_build_slice_call(tmp_path, monkeypatch):
    conn = _db(tmp_path)
    _seed(conn)
    first = draft(conn, "pA", make_params(), "v1",
                  apirouter_url="http://x", fetch=_capturing_fetch([]))

    def _boom(*a, **k):
        raise AssertionError("revise must not call report.build_slice")

    monkeypatch.setattr(reportmod, "build_slice", _boom)
    captured = []
    rev = revise(conn, first["dive_id"], "make it shorter",
                 apirouter_url="http://x", fetch=_capturing_fetch(captured))

    assert rev["kind"] == "revision"
    row = store.get_dive(conn, rev["dive_id"])
    assert row["parent_id"] == first["dive_id"]
    # The revise content is the PARENT markdown + the new steer, and no corpus was rebuilt.
    assert "A deep dive about Project Alpha." in captured[0]  # parent markdown replayed in
    assert "make it shorter" in captured[0]                   # the new steer
    conn.close()


# --------------------------- AC5: a second IDENTICAL draft is a cache hit (zero api calls)


def test_draft_identical_second_call_hits_cache(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    fetch = _counting_fetch(calls, text="Deep dive prose about Alpha.")

    first = draft(conn, "pA", make_params(), "same steer",
                  apirouter_url="http://x", fetch=fetch)
    assert len(calls) == 1                                    # one dispatch on the miss

    second = draft(conn, "pA", make_params(), "same steer",
                   apirouter_url="http://x", fetch=fetch)
    assert len(calls) == 1, "second identical draft must be a cache HIT (no api call)"
    assert second["markdown"] == first["markdown"]           # replayed verbatim

    # Both calls still write a draft dive row; only the api call is cached.
    assert _draft_dive_count(conn) == 2
    conn.close()


# --------------------------- AC6: an unreachable router leaves the run without prose, no raise


def test_draft_unreachable_router_no_prose_no_raise(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    result = draft(conn, "pA", make_params(), "x",
                   apirouter_url="http://x", fetch=_raising_fetch(calls))
    assert len(calls) == 1                 # it did attempt one dispatch
    assert not result["markdown"]          # None/empty - degraded
    assert result["narrated"] == 0
    assert _draft_dive_count(conn) == 1    # the row is still written
    conn.close()


def test_draft_unconfigured_router_no_prose_no_dispatch(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # No apirouter_url and a nonexistent env file -> the router never resolves; no dispatch.
    result = draft(conn, "pA", make_params(), "x", env_path=str(tmp_path / "none.env"))
    assert not result["markdown"]
    assert result["narrated"] == 0
    assert _draft_dive_count(conn) == 1
    conn.close()


# --------------------------- draft row shape, recon context, and error surfaces


def test_draft_writes_row_with_expected_shape(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    result = draft(conn, "pA", make_params(length="short"), "tight",
                   apirouter_url="http://x", fetch=_capturing_fetch([]))
    row = store.get_dive(conn, result["dive_id"])
    assert row["kind"] == "draft"
    assert row["parent_id"] is None
    assert row["narrated"] == 1
    assert row["prompt_version"] == deep_dive.PROMPT_VERSION
    assert row["steer"] == "tight"
    stored_params = json.loads(row["params_json"])
    assert stored_params["length"] == "short"
    assert stored_params["steer"] == "tight"            # steer rode into the params
    assert row["corpus_fingerprint"]                    # a real fingerprint was stamped
    conn.close()


def test_draft_includes_prior_recon_context(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    rec = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    captured = []
    draft(conn, "pA", make_params(), "", recon_id=rec["dive_id"],
          apirouter_url="http://x", fetch=_capturing_fetch(captured))
    content = captured[0]
    assert "recon" in content.lower()                   # labelled as a prior recon
    assert rec["positioning"][:20] in content           # the recon positioning rode in as context
    conn.close()


def test_draft_unknown_slug_surfaces_build_slice_valueerror(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    try:
        draft(conn, "nope", make_params(), "", env_path=str(tmp_path / "none.env"))
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for an unknown slug (from build_slice)")
    conn.close()


def test_draft_accepts_partial_kwargs_dict_as_params(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # A partial-kwargs dict must normalize via _as_params, filling defaults.
    result = draft(conn, "pA", {"visibility": "private-active"}, "hush",
                   apirouter_url="http://x", fetch=_capturing_fetch([]))
    stored = json.loads(store.get_dive(conn, result["dive_id"])["params_json"])
    assert stored["visibility"] == "private-active"
    assert stored["length"] == "medium"                 # default filled
    conn.close()


# --------------------------- revise: params inheritance, overrides, and error surfaces


def test_revise_inherits_parent_params_and_applies_overrides(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    first = draft(conn, "pA", make_params(length="long", register="technical"), "v1",
                  apirouter_url="http://x", fetch=_capturing_fetch([]))
    rev = revise(conn, first["dive_id"], "shorter please",
                 params_overrides={"length": "short"},
                 apirouter_url="http://x", fetch=_capturing_fetch([]))
    stored = json.loads(store.get_dive(conn, rev["dive_id"])["params_json"])
    assert stored["length"] == "short"          # override applied
    assert stored["register"] == "technical"    # inherited from the parent
    assert stored["steer"] == "shorter please"  # new steer set
    assert rev["dropped"] is None               # revise never carries a corpus-drop note
    conn.close()


def test_revise_missing_dive_raises_valueerror(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    try:
        revise(conn, 999999, "anything", env_path=str(tmp_path / "none.env"))
    except ValueError as e:
        assert "999999" in str(e)
    else:
        raise AssertionError("expected ValueError for a missing dive id")
    conn.close()


def test_revise_unreachable_router_degrades_and_still_writes_row(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    first = draft(conn, "pA", make_params(), "v1",
                  apirouter_url="http://x", fetch=_capturing_fetch([]))
    calls = []
    rev = revise(conn, first["dive_id"], "shorter",
                 apirouter_url="http://x", fetch=_raising_fetch(calls))
    assert len(calls) == 1
    assert not rev["markdown"]                  # degraded to no prose
    assert rev["narrated"] == 0
    row = store.get_dive(conn, rev["dive_id"])
    assert row["kind"] == "revision" and row["parent_id"] == first["dive_id"]
    conn.close()
