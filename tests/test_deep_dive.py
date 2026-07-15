"""Brief 02 - deep-dive engine: four-layer system-prompt assembly (worklog/deep_dive.py).

Proves the acceptance criteria: exactly one visibility block per visibility value, the
private-active stack strip, length -> word range + distinct max_tokens, stack explicit vs hidden,
the steer riding last after the subordination clause, and PROMPT_VERSION riding into the output
(and being bumpable). No network, no DB - the module is pure string assembly.
"""

import json
import urllib.error

import yaml  # dev/test env dependency only; worklog/ hand-emits frontmatter with NO runtime yaml.

from worklog import db as dbmod
from worklog import deep_dive
from worklog import report as reportmod
from worklog import report_agent
from worklog import store
from worklog.deep_dive import (
    build_system_prompt,
    draft,
    make_params,
    max_tokens_for,
    no_prose_message,
    recon,
    revise,
    timeout_for,
)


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


# ------------------------------------ AC (ticket 73): length -> distinct, ordered read-timeout


def test_timeout_scales_with_length_and_gives_long_headroom():
    short = timeout_for(make_params(length="short"))
    medium = timeout_for(make_params(length="medium"))
    long = timeout_for(make_params(length="long"))
    # Distinct and strictly increasing with length.
    assert short < medium < long, (short, medium, long)
    # A real long dive was observed at ~267s (ticket 73); the long ceiling must clear that with
    # headroom so the dispatch is never cut off mid-generation the way the old flat 120s was.
    assert long >= 267 * 2, f"long timeout {long} gives too little headroom over the observed ~267s"
    # An unknown length falls back to medium (well-formed, never zero).
    assert timeout_for(make_params(length="whatever")) == medium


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


# --------------------------- ticket 72: reuse a STORED recon (rebuild_recon / load_recon)


def test_rebuild_recon_reconstructs_result_and_stamps_id(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    fresh = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    row = store.get_dive(conn, fresh["dive_id"])
    rebuilt = deep_dive.rebuild_recon(row)
    assert rebuilt is not None
    # every field of the fresh result comes back, and dive_id/created_utc are stamped from the row.
    assert rebuilt["slug"] == "pA"
    assert rebuilt["stack"] == fresh["stack"]
    assert rebuilt["outline"] == fresh["outline"]
    assert rebuilt["dive_id"] == fresh["dive_id"]
    assert rebuilt["created_utc"] == row["created_utc"]
    conn.close()


def test_rebuild_recon_degrades_to_none_on_bad_input(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    assert deep_dive.rebuild_recon(None) is None                       # no row
    assert deep_dive.rebuild_recon({"id": 1, "markdown": None}) is None  # no body
    assert deep_dive.rebuild_recon({"id": 1, "markdown": "not json"}) is None  # malformed
    assert deep_dive.rebuild_recon({"id": 1, "markdown": "[1,2]"}) is None      # not a dict
    conn.close()


def test_load_recon_returns_latest_recon_with_staleness(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # none stored yet
    assert deep_dive.load_recon(conn, "pA") is None
    # run one recon -> load_recon pulls it back, stored=True, and (fresh) NOT stale: the recon
    # stamped the project's current fingerprint, which has not moved.
    fresh = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    loaded = deep_dive.load_recon(conn, "pA")
    assert loaded is not None
    assert loaded["dive_id"] == fresh["dive_id"]
    assert loaded["stored"] is True
    assert loaded["stale"] is False
    conn.close()


def test_load_recon_returns_the_newest_recon(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    second = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    loaded = deep_dive.load_recon(conn, "pA")
    assert loaded["dive_id"] == second["dive_id"]  # the LATEST recon, not the first
    conn.close()


def test_load_recon_marks_stale_when_fingerprint_supplied_differs(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    # A caller-supplied current fingerprint that differs from the stored one -> stale, no recompute.
    loaded = deep_dive.load_recon(conn, "pA", current_fp="a-different-fingerprint")
    assert loaded["stale"] is True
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


# A LINT-CLEAN deep dive: both required H2 sections, no em-dash, no ZRT, no banned marketing word,
# no numbers. The brief-04 draft/revise stubs reply with this so the brief-05 lint gate finds no
# FAIL and dispatches NO repair - the corpus-assembly and cache/never-raises acceptances stay about
# exactly one dispatch. (The dirty variant below is used to exercise the repair path on purpose.)
_CLEAN_DIVE = (
    "I built Project Alpha to scratch my own itch.\n\n"
    "## Origin\n\n"
    "It started as a quick tool for my own workflow.\n\n"
    "## Throughline\n\n"
    "It connects to the larger body of work on this site.\n\n"
    "## Current Status\n\n"
    "Public and live today.\n"
)

# The same dive but with an em-dash in the opening: a single hard FAIL, both sections present.
_DIRTY_DIVE = (
    "I built Project Alpha " + chr(0x2014) + " a small tool.\n\n"
    "## Throughline\n\n"
    "It connects to the larger body of work.\n\n"
    "## Current Status\n\n"
    "Public and live today.\n"
)


def _capturing_fetch(captured, text=_CLEAN_DIVE):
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
    assert "Project Alpha" in captured[0]                     # parent markdown replayed in
    assert "make it shorter" in captured[0]                   # the new steer
    conn.close()


# --------------------------- AC5: a second IDENTICAL draft is a cache hit (zero api calls)


def test_draft_identical_second_call_hits_cache(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    fetch = _counting_fetch(calls, text=_CLEAN_DIVE)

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
    # The router WAS configured (a url resolved), so this is a reached-but-failed dispatch, and the
    # surfaced message must NOT claim the router is unconfigured (ticket 73).
    assert result["router_configured"] is True
    assert "not configured" not in no_prose_message(result)
    conn.close()


def test_draft_unconfigured_router_no_prose_no_dispatch(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # No apirouter_url and a nonexistent env file -> the router never resolves; no dispatch.
    result = draft(conn, "pA", make_params(), "x", env_path=str(tmp_path / "none.env"))
    assert not result["markdown"]
    assert result["narrated"] == 0
    assert _draft_dive_count(conn) == 1
    # No router resolved -> the honest message IS "not configured or unreachable" (ticket 73).
    assert result["router_configured"] is False
    assert "not configured or unreachable" in no_prose_message(result)
    conn.close()


def test_draft_timeout_reports_timeout_not_config(tmp_path):
    """Ticket 73: a configured router whose dispatch TIMES OUT is reported as a non-response, NOT as
    'api-router not configured or unreachable' - the misdiagnosis that sent the operator to check
    config when the router was fine."""
    conn = _db(tmp_path)
    _seed(conn)

    def _timeout_fetch(url, body, headers, timeout):
        raise TimeoutError("timed out")

    result = draft(conn, "pA", make_params(), "x",
                   apirouter_url="http://x", fetch=_timeout_fetch)
    assert not result["markdown"]                     # degraded, never raised
    assert result["router_configured"] is True        # the router DID resolve
    msg = no_prose_message(result)
    assert "not configured" not in msg                # not misdiagnosed as a config problem
    assert "did not respond" in msg                   # named as a non-response (timeout)
    conn.close()


def test_draft_passes_length_aware_timeout_to_transport(tmp_path):
    """Ticket 73: a long dive hands the transport a read-timeout with real headroom (timeout_for
    long = 600s), not the old flat 120s that cut the ~267s generation off."""
    conn = _db(tmp_path)
    _seed(conn)
    seen = {}

    def _timeout_capturing_fetch(url, body, headers, timeout):
        seen["timeout"] = timeout
        return _messages_reply(_CLEAN_DIVE)

    result = draft(conn, "pA", make_params(length="long"), "x",
                   apirouter_url="http://x", fetch=_timeout_capturing_fetch)
    assert result["markdown"]                                  # produced (would NOT have at 120s)
    assert seen["timeout"] == timeout_for(make_params(length="long"))
    assert seen["timeout"] >= 267                              # clears the observed long-dive time
    conn.close()


def test_no_prose_message_distinguishes_configured_from_not():
    """The shared surface helper picks its wording off router_configured, and a result missing the
    flag degrades to the conservative 'not configured' message."""
    configured = no_prose_message({"markdown": None, "router_configured": True})
    unconfigured = no_prose_message({"markdown": None, "router_configured": False})
    assert "not configured" not in configured and "did not respond" in configured
    assert "not configured or unreachable" in unconfigured
    # A legacy/partial result with no flag stays safe (conservative unconfigured wording).
    assert "not configured or unreachable" in no_prose_message({"markdown": None})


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


# =============================================================== brief 05: lint gate (lint())
# lint() is a PURE function, so it is exercised directly with hand-built markdown + a facts dict
# (no conn, no dispatch). lint_and_repair() and the draft wiring are exercised with the same injected
# counting fetch used above, so the "exactly one repair, even if it still fails" bound is asserted by
# call count. All dash chars are referenced by escape (chr(0x2014)/chr(0x2013)) so this file stays
# pure ASCII.


def _facts(corpus="", stack=None):
    return {"corpus_text": corpus, "stack": list(stack or [])}


# a small clean tail so a single targeted rule is the only FAIL under test.
_SECTIONS = "\n\n## Throughline\n\nx\n\n## Current Status\n\ny\n"


# --------------------------- AC: an em-dash (or en-dash) anywhere is a FAIL


def test_lint_em_dash_is_a_fail():
    md = "I built it " + chr(0x2014) + " fast." + _SECTIONS      # em-dash
    v = deep_dive.lint(md, make_params(), _facts())
    assert any(x["rule"] == "em-dash" and x["severity"] == "fail" for x in v)


def test_lint_en_dash_is_a_fail():
    md = "Range 1 " + chr(0x2013) + " 2." + _SECTIONS            # en-dash
    v = deep_dive.lint(md, make_params(), _facts(corpus="1 2"))
    assert any(x["rule"] == "em-dash" and x["severity"] == "fail" for x in v)


# --------------------------- AC: naming ZRT is a FAIL


def test_lint_zrt_is_a_fail_but_not_inside_another_token():
    md = "I worked at ZRT on assays." + _SECTIONS
    v = deep_dive.lint(md, make_params(), _facts())
    assert any(x["rule"] == "zrt" and x["severity"] == "fail" for x in v)
    # a word boundary: ZRT embedded in another token does not trip the rule.
    clean = "The aZRTb identifier." + _SECTIONS
    assert not any(x["rule"] == "zrt" for x in deep_dive.lint(clean, make_params(), _facts()))


# --------------------------- AC: a banned marketing word is a FAIL, derived from the shared set


def test_lint_banned_word_is_a_fail_from_the_shared_set():
    md = "A seamless, cutting-edge tool." + _SECTIONS
    v = deep_dive.lint(md, make_params(), _facts())
    terms = {x["text"] for x in v if x["rule"] == "banned-word"}
    assert "seamless" in terms and "cutting-edge" in terms         # one per distinct banned term
    # SINGLE source of truth: the lint's term set is exactly what _BANNED_WORDS yields.
    assert set(deep_dive._BANNED_TERMS) == {
        t.strip().strip('"').strip()
        for t in deep_dive._BANNED_WORDS.split(",")
        if t.strip()
    }


# --------------------------- AC: a missing Throughline section is a FAIL


def test_lint_missing_throughline_is_a_fail():
    md = "Body text.\n\n## Current Status\n\nLive today.\n"        # has Status, lacks Throughline
    v = deep_dive.lint(md, make_params(), _facts())
    assert any(x["rule"] == "missing-throughline" and x["severity"] == "fail" for x in v)
    assert not any(x["rule"] == "missing-current-status" for x in v)


# --------------------------- AC: a private-visibility dive naming a framework is a FAIL (only there)


def test_lint_private_framework_is_a_fail_public_is_not():
    md = "I built this with React and it works." + _SECTIONS
    priv = deep_dive.lint(md, make_params(visibility="private-active"), _facts())
    assert any(x["rule"] == "private-stack-leak" and x["text"] == "React" for x in priv)
    # the SAME text under public-live does NOT trip the private-stack-leak rule.
    pub = deep_dive.lint(md, make_params(visibility="public-live"), _facts())
    assert not any(x["rule"] == "private-stack-leak" for x in pub)


def test_lint_private_leak_uses_project_stack_and_repo_count():
    md = "Built on Widgetron across 4 repos." + _SECTIONS
    v = deep_dive.lint(md, make_params(visibility="private-active"), _facts(stack=["Widgetron"]))
    texts = {x["text"] for x in v if x["rule"] == "private-stack-leak"}
    assert "Widgetron" in texts                         # project-specific stack term (case-insens.)
    assert any("repo" in t.lower() for t in texts)      # the repo-count phrase


# --------------------------- AC: a number absent from the corpus is a WARN, never a FAIL


def test_lint_number_absent_from_corpus_is_a_warn_not_a_fail():
    md = "We shipped 4242 units." + _SECTIONS
    v = deep_dive.lint(md, make_params(), _facts(corpus="nothing like that number here"))
    nums = [x for x in v if x["rule"] == "unverified-number"]
    assert nums and all(x["severity"] == "warn" for x in nums)      # WARN, never FAIL
    assert not any(x["severity"] == "fail" and x["rule"] == "unverified-number" for x in v)
    # a number that IS in the corpus is not warned.
    ok = deep_dive.lint(md, make_params(), _facts(corpus="we shipped 4242 units for sure"))
    assert not any(x["rule"] == "unverified-number" for x in ok)


# --------------------------- AC: lint_and_repair dispatches EXACTLY ONCE, never a loop


def test_lint_and_repair_one_dispatch_even_if_still_failing(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    dirty = "Body " + chr(0x2014) + " more." + _SECTIONS
    # The repair returns the SAME still-failing text: the gate must NOT try again.
    fetch = _counting_fetch(calls, text=dirty)
    final_md, residual, repaired = deep_dive.lint_and_repair(
        conn, dirty, make_params(), _facts(),
        apirouter_url="http://x", fetch=fetch,
    )
    assert len(calls) == 1                                          # exactly ONE repair dispatch
    assert repaired is True
    assert any(x["rule"] == "em-dash" for x in residual)           # still failing, but no 2nd try
    assert final_md == dirty.strip()          # the repaired text (dispatch path strips whitespace)
    conn.close()


def test_lint_and_repair_clean_input_makes_no_dispatch(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    final_md, residual, repaired = deep_dive.lint_and_repair(
        conn, _CLEAN_DIVE, make_params(), _facts(),
        apirouter_url="http://x", fetch=_counting_fetch(calls),
    )
    assert calls == []                    # no FAIL -> no repair dispatch at all
    assert repaired is False
    assert final_md == _CLEAN_DIVE
    conn.close()


def test_lint_and_repair_router_down_returns_original_unrepaired(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    dirty = "Body " + chr(0x2014) + " more." + _SECTIONS
    final_md, residual, repaired = deep_dive.lint_and_repair(
        conn, dirty, make_params(), _facts(),
        apirouter_url="http://x", fetch=_raising_fetch(calls),
    )
    assert len(calls) == 1                # it attempted the one dispatch
    assert repaired is False              # router down -> original returned, unrepaired
    assert final_md == dirty
    assert any(x["rule"] == "em-dash" for x in residual)
    conn.close()


# --------------------------- AC: a failing draft triggers exactly ONE repair (1 draft + 1 repair)


def test_failing_draft_triggers_exactly_one_repair_and_persists_residual(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    # The draft prose contains an em-dash; the repair returns the same still-failing text.
    result = draft(conn, "pA", make_params(), "steer",
                   apirouter_url="http://x", fetch=_counting_fetch(calls, text=_DIRTY_DIVE))
    assert len(calls) == 2                # 1 draft dispatch + 1 repair dispatch, never a third
    # residual persisted on the row AND surfaced to the caller, identical.
    row = store.get_dive(conn, result["dive_id"])
    assert json.loads(row["lint_json"]) == result["lint"]
    assert any(x["rule"] == "em-dash" for x in result["lint"])
    conn.close()


def test_clean_draft_persists_empty_lint_and_no_repair(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    calls = []
    result = draft(conn, "pA", make_params(), "steer",
                   apirouter_url="http://x", fetch=_counting_fetch(calls, text=_CLEAN_DIVE))
    assert len(calls) == 1                # clean draft -> one dispatch, no repair
    assert result["lint"] == []
    row = store.get_dive(conn, result["dive_id"])
    assert json.loads(row["lint_json"]) == []
    conn.close()


def test_draft_router_down_skips_lint_null_lint_json(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    result = draft(conn, "pA", make_params(), "x", env_path=str(tmp_path / "none.env"))
    assert result["lint"] == []           # no prose -> lint skipped, empty for the caller
    row = store.get_dive(conn, result["dive_id"])
    assert row["lint_json"] is None       # ... and NULL on the row
    conn.close()


# =============================================================== brief 06: mdx render (render_dive)
# render_dive is PURE (no conn, no dispatch), so it is exercised directly on hand-built bodies + a
# yaml.safe_load round-trip that proves the emitted frontmatter is valid YAML with the exact site
# contract (fixed section/template, unquoted dates, no dashes). The draft/revise wiring is exercised
# with the same injected counting fetch used above, so "mdx stored when format==mdx, None otherwise"
# is asserted straight off the stored row. All dash chars stay referenced by escape (chr(0x2014) /
# chr(0x2013)) so this file remains pure ASCII.

# A lint-clean body (no frontmatter): a real opening paragraph, then the two required H2 sections.
_MDX_BODY = (
    "I built Project Alpha to scratch my own itch, and it grew into a small tool.\n\n"
    "## Origin\n\n"
    "It started as a quick script for my own workflow.\n\n"
    "## Throughline\n\n"
    "It connects to the larger body of work on this site.\n\n"
    "## Current Status\n\n"
    "Public and live today.\n"
)


def _frontmatter_block(mdx):
    """The YAML text between the first two '---' fences of a rendered MDX string."""
    lines = mdx.splitlines()
    assert lines[0] == "---", "mdx must open with a frontmatter fence"
    end = lines.index("---", 1)
    return "\n".join(lines[1:end])


# --------------------------- AC: format=md emits NO frontmatter block, mdx is None


def test_render_dive_md_has_no_frontmatter():
    out = deep_dive.render_dive(_MDX_BODY, make_params(format="md"),
                                slug="alpha", display_name="Project Alpha")
    assert out["mdx"] is None                          # md -> no frontmatter emitted at all
    assert not out["markdown"].startswith("---")       # body only
    assert out["markdown"] == _MDX_BODY                # linted body, as-is


# --------------------------- AC: format=mdx emits valid YAML with every required field


def test_render_dive_mdx_frontmatter_is_valid_yaml_with_required_fields():
    out = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"),
        slug="alpha", display_name="Project Alpha", now_date="2026-07-13",
    )
    assert out["mdx"].startswith("---")
    fm = yaml.safe_load(_frontmatter_block(out["mdx"]))
    for field in ("title", "description", "section", "nav_title",
                  "template", "date_created", "date_updated"):
        assert field in fm, f"{field} missing from frontmatter"
    assert fm["section"] == "Project Deep Dives"        # fixed field
    assert fm["template"] == "longform"                 # fixed field
    assert fm["title"] == "Project Alpha"               # falls back to display_name
    assert fm["nav_title"] == "Project Alpha"
    assert "nav_order" not in fm                         # omitted, never fabricated
    assert fm["description"].startswith("I built Project Alpha")  # derived from the body
    # the body follows the closing fence.
    assert out["mdx"].split("---", 2)[2].lstrip().startswith("I built Project Alpha")


def test_render_dive_mdx_supplied_fields_win_and_nav_order_is_emitted():
    out = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"),
        slug="alpha", display_name="Project Alpha",
        title="Custom Title", description="A custom description.",
        nav_title="Nav", nav_order=70,
    )
    fm = yaml.safe_load(_frontmatter_block(out["mdx"]))
    assert fm["title"] == "Custom Title"
    assert fm["description"] == "A custom description."
    assert fm["nav_title"] == "Nav"
    assert fm["nav_order"] == 70


# --------------------------- AC: a colliding nav_order is reported as a violation


def test_render_dive_nav_order_collision_is_a_violation():
    out = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"),
        slug="alpha", display_name="Project Alpha",
        nav_order=50, existing_nav_orders=[4, 50, 160],
    )
    assert any(v["rule"] == "nav-order-collision" and v["severity"] == "fail"
               for v in out["violations"]), out["violations"]
    # SURFACED, not dropped: the number is still emitted.
    fm = yaml.safe_load(_frontmatter_block(out["mdx"]))
    assert fm["nav_order"] == 50


def test_render_dive_no_collision_when_unique_or_unchecked():
    unique = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"),
        nav_order=51, existing_nav_orders=[4, 50, 160],
    )
    assert not any(v["rule"] == "nav-order-collision" for v in unique["violations"])
    # no existing set supplied -> no collision check even on an otherwise-taken number.
    unchecked = deep_dive.render_dive(_MDX_BODY, make_params(format="mdx"), nav_order=50)
    assert not any(v["rule"] == "nav-order-collision" for v in unchecked["violations"])


# --------------------------- AC: date_created preserved, date_updated is the run date


def test_render_dive_preserves_date_created_and_stamps_updated():
    out = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"),
        slug="alpha", display_name="Project Alpha",
        date_created="2026-02-20", now_date="2026-07-13",
    )
    fm = yaml.safe_load(_frontmatter_block(out["mdx"]))
    assert str(fm["date_created"]) == "2026-02-20"      # preserved from the existing dive
    assert str(fm["date_updated"]) == "2026-07-13"      # always the run date
    # unquoted YYYY-MM-DD parses to a date, not a string.
    import datetime as _dt
    assert isinstance(fm["date_created"], _dt.date)


def test_render_dive_date_created_defaults_to_run_date_when_absent():
    out = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"), now_date="2026-07-13",
    )
    fm = yaml.safe_load(_frontmatter_block(out["mdx"]))
    assert str(fm["date_created"]) == "2026-07-13"
    assert str(fm["date_updated"]) == "2026-07-13"


# --------------------------- AC: the rendered MDX contains no em-dash or en-dash


def test_render_dive_mdx_has_no_dashes():
    out = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"),
        slug="alpha", display_name="Project Alpha",
    )
    assert chr(0x2014) not in out["mdx"]                # em-dash
    assert chr(0x2013) not in out["mdx"]                # en-dash


def test_render_dive_description_is_truncated_and_dash_free():
    # A long single-paragraph body forces truncation; the '...' marker is ASCII, never an em-dash.
    long_body = ("word " * 80).strip() + _SECTIONS
    out = deep_dive.render_dive(long_body, make_params(format="mdx"), slug="alpha")
    fm = yaml.safe_load(_frontmatter_block(out["mdx"]))
    assert len(fm["description"]) <= 170                # ~160 + the ASCII ellipsis
    assert fm["description"].endswith("...")
    assert chr(0x2014) not in out["mdx"] and chr(0x2013) not in out["mdx"]


def test_render_dive_string_scalars_survive_embedded_quotes_and_colons():
    # json.dumps makes a valid YAML double-quoted flow scalar even with quotes/colons inside.
    tricky = 'Alpha: the "real" story'
    out = deep_dive.render_dive(
        _MDX_BODY, make_params(format="mdx"), title=tricky, description=tricky,
    )
    fm = yaml.safe_load(_frontmatter_block(out["mdx"]))
    assert fm["title"] == tricky
    assert fm["description"] == tricky


# --------------------------- wiring: draft/revise store the mdx column only for format=mdx


def test_draft_mdx_format_stores_mdx_column(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    result = draft(conn, "pA", make_params(format="mdx"), "steer",
                   apirouter_url="http://x", fetch=_counting_fetch([], text=_CLEAN_DIVE))
    row = store.get_dive(conn, result["dive_id"])
    assert row["mdx"] is not None
    assert row["mdx"].startswith("---")
    fm = yaml.safe_load(_frontmatter_block(row["mdx"]))
    assert fm["title"] == "Project Alpha"               # title from the project's display_name
    assert fm["section"] == "Project Deep Dives"
    # the markdown column is UNCHANGED (the body, no frontmatter). The dispatch path strips
    # surrounding whitespace, so it is the stripped clean dive.
    assert row["markdown"] == _CLEAN_DIVE.strip()
    assert not row["markdown"].startswith("---")
    conn.close()


def test_draft_md_format_leaves_mdx_column_null(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    result = draft(conn, "pA", make_params(format="md"), "steer",
                   apirouter_url="http://x", fetch=_counting_fetch([], text=_CLEAN_DIVE))
    row = store.get_dive(conn, result["dive_id"])
    assert row["mdx"] is None
    conn.close()


def test_revise_mdx_format_stores_mdx_column(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    first = draft(conn, "pA", make_params(format="mdx"), "v1",
                  apirouter_url="http://x", fetch=_counting_fetch([], text=_CLEAN_DIVE))
    rev = revise(conn, first["dive_id"], "tighten it",
                 apirouter_url="http://x", fetch=_capturing_fetch([], text=_CLEAN_DIVE))
    row = store.get_dive(conn, rev["dive_id"])
    assert row["kind"] == "revision"
    assert row["mdx"] is not None and row["mdx"].startswith("---")
    fm = yaml.safe_load(_frontmatter_block(row["mdx"]))
    assert fm["title"] == "Project Alpha"               # looked up from the projects table
    conn.close()


# =============================================================== brief 08: site content (ticket 64)
# The site's own published prose about a project (its deep-dive .mdx, project-card .json, and case
# .json) is read out of repo_files - under the site project's repo_id - as PRIOR ART: the current
# published framing + a voice reference, CLEARLY distinct from the git corpus (ground truth). A cfg
# dict is INJECTED so no worklog.toml on disk is touched; the api-router uses the same injected
# capturing/counting fetch as brief 04 so no network is touched.

# A deep-dive .mdx with a YAML frontmatter carrying date_updated, plus distinctive body markers a
# test can grep out of the assembled draft user content. ASCII only (dashes stay out of the body).
_SITE_DIVE_MDX = (
    "---\n"
    'title: "Johnny Alpha"\n'
    "section: \"Project Deep Dives\"\n"
    "date_updated: 2026-03-05\n"
    "---\n\n"
    "PUBLISHED_ALPHA_MARKER - this is the current live framing of Project Alpha.\n"
)
_SITE_CARD_JSON = '{"name": "Alpha", "tagline": "CARD_MARKER a solo build"}'
_SITE_CASE_JSON = '{"case": "CASE_MARKER peak shaver"}'

# Maps the fixture project "pA" to the seeded site files. site_project matches the seeded site repo.
_SITE_CFG = {
    "site_content": {
        "site_project": "throughlinetech-site",
        "projects": [
            {
                "project_slug": "pA",
                "dive_mdx": "src/content/pages/deep-dives/alpha.mdx",
                "card_json": "src/content/projects/alpha.json",
                "case_json": ["src/content/cases/alpha-one.json"],
            }
        ],
    }
}


def _seed_site(conn, *, dive_mdx=_SITE_DIVE_MDX,
               dive_updated="2026-04-01T00:00:00+00:00"):
    """Insert a throughlinetech-site project + repo + the three mapped repo_files (dive/card/case)."""
    conn.execute(
        "INSERT INTO projects(project_slug, display_name, domain, status) VALUES "
        "('throughlinetech-site','Throughline website','company web','shipped')"
    )
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, primary_language, canonical_name, "
        "github_full_name, remote_url, is_excluded) VALUES "
        "('r_site','throughlinetech-site','TypeScript','throughlinetech','tl/throughlinetech',"
        "'https://github.com/tl/throughlinetech',0)"
    )
    conn.executemany(
        "INSERT INTO repo_files(repo_id, path, blob_sha, lang, content, is_doc, updated_utc) VALUES "
        "(?,?,?,?,?,?,?)",
        [
            ("r_site", "src/content/pages/deep-dives/alpha.mdx", "sm", "MDX", dive_mdx, 1,
             dive_updated),
            ("r_site", "src/content/projects/alpha.json", "sc", "JSON", _SITE_CARD_JSON, 0,
             dive_updated),
            ("r_site", "src/content/cases/alpha-one.json", "sk", "JSON", _SITE_CASE_JSON, 0,
             dive_updated),
        ],
    )
    conn.commit()


# --------------------------- AC: a MAPPED project receives its site mdx as prior art in the draft


def test_draft_includes_site_content_as_prior_art(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    _seed_site(conn)
    captured = []
    draft(conn, "pA", make_params(), "", cfg=_SITE_CFG,
          apirouter_url="http://x", fetch=_capturing_fetch(captured))
    content = captured[0]
    # The site prose rode into the draft user content...
    assert "PUBLISHED_ALPHA_MARKER" in content          # the deep-dive mdx body
    assert "CARD_MARKER" in content                      # the project-card json
    assert "CASE_MARKER" in content                      # the case-study json
    # ... under a PRIOR-ART label that is VISIBLY DISTINCT from the ground-truth corpus label.
    assert "PRIOR ART" in content
    assert "current published framing" in content.lower()
    assert "voice reference" in content.lower()
    corpus_label = "Corpus (ground the write-up ONLY in the text below)"
    assert corpus_label in content
    # prior art is placed BEFORE the corpus label (distinct section, not part of the ground truth).
    assert content.index("PRIOR ART") < content.index(corpus_label)
    conn.close()


# --------------------------- AC: an UNMAPPED project runs normally, no site content, no error


def test_draft_unmapped_project_has_no_site_content_and_no_error(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    _seed_site(conn)
    captured = []
    # cfg maps "other", not "pA": pA is unmapped -> no site content, and no error.
    cfg = {"site_content": {"site_project": "throughlinetech-site",
                            "projects": [{"project_slug": "other",
                                          "dive_mdx": "x.mdx"}]}}
    result = draft(conn, "pA", make_params(), "", cfg=cfg,
                   apirouter_url="http://x", fetch=_capturing_fetch(captured))
    assert "PRIOR ART" not in captured[0]
    assert result["markdown"]                            # the run completed normally
    conn.close()


def test_draft_no_site_content_config_at_all_runs_normally(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    captured = []
    # cfg has no [site_content] table -> load returns None, draft proceeds with no site block.
    result = draft(conn, "pA", make_params(), "", cfg={},
                   apirouter_url="http://x", fetch=_capturing_fetch(captured))
    assert "PRIOR ART" not in captured[0]
    assert result["markdown"]
    conn.close()


# --------------------------- AC: recon reports the published-dive existence + date (mapped vs not)


def test_recon_reports_published_dive_for_mapped_project(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    _seed_site(conn)
    result = recon(conn, "pA", cfg=_SITE_CFG, env_path=str(tmp_path / "none.env"))
    pd = result["published_dive"]
    assert pd["exists"] is True
    assert pd["updated"] == "2026-03-05"                 # from the mdx frontmatter date_updated
    assert pd["path"] == "src/content/pages/deep-dives/alpha.mdx"
    # the field round-trips through the stored recon JSON (reconstructable by id).
    stored = json.loads(store.get_dive(conn, result["dive_id"])["markdown"])
    assert stored["published_dive"]["exists"] is True
    conn.close()


def test_recon_reports_no_published_dive_for_unmapped_project(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # cfg=None -> the real worklog.toml is read; "pA" is not mapped there -> no published dive.
    result = recon(conn, "pA", env_path=str(tmp_path / "none.env"))
    assert result["published_dive"] == {"exists": False, "updated": None, "path": None}
    conn.close()


# --------------------------- loader unit behavior: fallback date, missing file, unmapped


def test_load_site_content_falls_back_to_harvest_timestamp(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # A dive mdx whose frontmatter carries NO date_updated -> the harvest timestamp is used instead.
    no_date_mdx = "---\ntitle: x\n---\n\nbody only, no updated date\n"
    _seed_site(conn, dive_mdx=no_date_mdx, dive_updated="2026-05-09T00:00:00+00:00")
    site = deep_dive.load_site_content(conn, "pA", cfg=_SITE_CFG)
    assert site["published_dive"]["exists"] is True
    assert site["published_dive"]["updated"] == "2026-05-09T00:00:00+00:00"
    conn.close()


def test_load_site_content_missing_file_degrades_not_error(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    conn.execute(
        "INSERT INTO projects(project_slug, display_name) VALUES ('throughlinetech-site','Site')"
    )
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, canonical_name, is_excluded) VALUES "
        "('r_s3','throughlinetech-site','throughlinetech',0)"
    )
    conn.commit()
    # The mapped path is not harvested: the dive degrades to ABSENT content, exists is False, no error.
    cfg = {"site_content": {"site_project": "throughlinetech-site",
                            "projects": [{"project_slug": "pA", "dive_mdx": "missing.mdx"}]}}
    site = deep_dive.load_site_content(conn, "pA", cfg=cfg)
    assert site is not None
    assert site["dive"] is None
    assert site["published_dive"]["exists"] is False
    conn.close()


def test_load_site_content_unmapped_returns_none(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    # slug not in projects -> None; no site_content table at all -> None.
    empty = {"site_content": {"site_project": "throughlinetech-site", "projects": []}}
    assert deep_dive.load_site_content(conn, "pA", cfg=empty) is None
    assert deep_dive.load_site_content(conn, "pA", cfg={}) is None
    conn.close()


def test_load_site_content_excluded_site_repo_yields_no_files(tmp_path):
    conn = _db(tmp_path)
    _seed(conn)
    conn.execute(
        "INSERT INTO projects(project_slug, display_name) VALUES ('throughlinetech-site','Site')"
    )
    # An EXCLUDED site repo must not contribute files: exists degrades to False.
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, canonical_name, is_excluded) VALUES "
        "('r_exsite','throughlinetech-site','throughlinetech',1)"
    )
    conn.execute(
        "INSERT INTO repo_files(repo_id, path, blob_sha, lang, content, is_doc) VALUES "
        "('r_exsite','d.mdx','s','MDX','---\ndate_updated: 2026-01-01\n---\nbody',1)"
    )
    conn.commit()
    cfg = {"site_content": {"site_project": "throughlinetech-site",
                            "projects": [{"project_slug": "pA", "dive_mdx": "d.mdx"}]}}
    site = deep_dive.load_site_content(conn, "pA", cfg=cfg)
    assert site["published_dive"]["exists"] is False     # the excluded repo does not contribute
    conn.close()


# =========================================================== brief 09: seed backfill (ticket 65)
# The origin stories already written across the published deep dives are lifted VERBATIM into
# deep_dive_seeds by backfill_seeds_from_dives - PURE python, no model dispatch. Fixtures are
# synthetic dives modeled on the real ones: a leading YAML frontmatter (with date_updated), then the
# ORIGIN as the first '## ' H2 section and a '## Current Status' section whose framing drives the
# conservative visibility inference. A cfg dict is INJECTED so no worklog.toml on disk is touched.

# solarseed-modeled: the CABIN-QUOTE origin (mentions building a cabin in Welches, Oregon + a ~$50K
# solar quote) and a clearly-public Current Status.
_BODY_SOLAR = (
    "import Chart from '../../components/Chart.astro';\n\n"
    "## The Origin\n\n"
    "It started with a quote. We had built a cabin from scratch in Welches, Oregon, and when it "
    "came time to power it the quotes came back: $30K, $42K, $50K. So I built my own controller "
    "instead.\n\n"
    "## What I Built\n\n"
    "A home solar controller that runs on the edge.\n\n"
    "## Current Status\n\n"
    "Live at solarseed.example, and running every day.\n"
)

# rejog-modeled private-active framing. Deliberately opens with a NON-origin H2 (a hook / problem
# statement) BEFORE the origin, so the backfill must target the origin BY HEADING, not lift the first
# H2 ("## The Problem") - see test_backfill_origin_targets_origin_heading_not_first_h2.
_BODY_PRIVATE = (
    "## The Problem\n\n"
    "I needed a context engine I could actually trust with my own daily notes.\n\n"
    "## The Origin\n\n"
    "Rejog began as a weekend hack to index the notes on my own laptop.\n\n"
    "## Current Status\n\n"
    "Private, active, and something I use every day.\n"
)

# the-image-depot-modeled backlog framing (note 'actively designed' must NOT read as private-active).
# Also origin-second, and uses a bare "## Origin" heading (no leading article) to exercise the other
# heading form.
_BODY_BACKLOG = (
    "## The Problem\n\n"
    "Scanning a large image library for the shots worth keeping is tedious.\n\n"
    "## Origin\n\n"
    "The image depot grew out of a script I wrote to cull my own photos after a trip.\n\n"
    "## Current Status\n\n"
    "In the backlog, but actively designed.\n"
)

# A dive with a single non-"origin"-worded H2 and no explicit origin heading. By SITE CONVENTION the
# first H2 IS the origin (titled variously - "The Premise", "The Problem"), so with no origin-titled
# section to override it the backfill falls back to this first H2 - see
# test_backfill_no_origin_heading_falls_back_to_first_h2.
_BODY_PROBLEM_ONLY = (
    "## The Premise\n\n"
    "There was no easy way to do the thing, so this project exists to fix it.\n\n"
    "## Current Status\n\n"
    "Active.\n"
)

# codenoscopy-modeled AMBIGUOUS framing: a bare 'Active.' with no public/private signal -> UNSET.
_BODY_AMBIGUOUS = (
    "## The Origin\n\n"
    "A scanner I wanted for myself, to read a codebase the way a reviewer would.\n\n"
    "## Current Status\n\n"
    "Active.\n"
)

# A published dive whose body has NO H2 section at all -> no extractable origin.
_BODY_NO_ORIGIN = (
    "Just a paragraph of prose with no section headings at all, so there is nothing to extract "
    "as an origin section here.\n"
)


def _backfill_db(tmp_path):
    """A migrated db with a throughlinetech-site project + repo (the site files' host)."""
    conn = _db(tmp_path)
    conn.execute(
        "INSERT INTO projects(project_slug, display_name, domain, status) VALUES "
        "('throughlinetech-site','Throughline website','company web','shipped')"
    )
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, canonical_name, remote_url, is_excluded) VALUES "
        "('r_site','throughlinetech-site','throughlinetech',"
        "'https://github.com/tl/throughlinetech',0)"
    )
    return conn


def _add_dive(conn, slug, body, *, date_updated="2026-03-05",
              dive_updated="2026-04-01T00:00:00+00:00"):
    """Insert a worklog project + its harvested site dive mdx (frontmatter + body); return the path."""
    conn.execute("INSERT INTO projects(project_slug, display_name) VALUES (?,?)", (slug, slug))
    if date_updated:
        fm = '---\ntitle: "%s"\ndate_updated: %s\n---\n\n' % (slug, date_updated)
    else:
        fm = "---\ntitle: x\n---\n\n"
    path = "src/content/pages/deep-dives/%s.mdx" % slug
    conn.execute(
        "INSERT INTO repo_files(repo_id, path, blob_sha, lang, content, is_doc, updated_utc) "
        "VALUES ('r_site', ?, 's', 'MDX', ?, 1, ?)",
        (path, fm + body, dive_updated),
    )
    return path


def _setup_backfill(tmp_path):
    """Six mapped projects: solarseed (cabin origin, origin-first), a private and a backlog dive that
    open with a NON-origin H2 before the origin (the by-heading regression), an ambiguous-visibility
    dive, a no-H2 (no-origin) dive, and a premise-titled dive with no origin heading (first-H2 fallback).
    Returns (conn, injected cfg)."""
    conn = _backfill_db(tmp_path)
    mapping = [
        ("solarseed", _BODY_SOLAR),
        ("rejog-core", _BODY_PRIVATE),
        ("theimagedepot", _BODY_BACKLOG),
        ("codenoscopy", _BODY_AMBIGUOUS),
        ("nohead", _BODY_NO_ORIGIN),
        ("problemfirst", _BODY_PROBLEM_ONLY),
    ]
    projects = []
    for slug, body in mapping:
        path = _add_dive(conn, slug, body)
        projects.append({"project_slug": slug, "dive_mdx": path})
    conn.commit()
    cfg = {"site_content": {"site_project": "throughlinetech-site", "projects": projects}}
    return conn, cfg


# --------------------------- AC: every mapped project WITH a published dive gets a seed


def test_backfill_seeds_every_mapped_project_with_a_dive(tmp_path):
    conn, cfg = _setup_backfill(tmp_path)
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    for slug in ("solarseed", "rejog-core", "theimagedepot", "codenoscopy"):
        assert store.get_seed(conn, slug) is not None       # a seed row per project with an origin
        assert slug in summary["seeded"]
    conn.close()


# --------------------------- AC: the solarseed origin is the CABIN-QUOTE, verbatim (not summarized)


def test_backfill_solarseed_origin_is_the_cabin_quote_verbatim(tmp_path):
    conn, cfg = _setup_backfill(tmp_path)
    deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    origin = store.get_seed(conn, "solarseed")["origin_note"]
    assert "cabin" in origin
    assert "$50K" in origin
    # VERBATIM: the real dive text, not a paraphrase (and the heading line is not part of the prose).
    assert "It started with a quote." in origin
    assert "The Origin" not in origin
    conn.close()


# --------------------------- AC: a dive with no extractable origin is REPORTED, not guessed at


def test_backfill_no_h2_dive_is_reported_not_seeded(tmp_path):
    conn, cfg = _setup_backfill(tmp_path)
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    assert "nohead" in summary["no_origin"]                 # reported...
    assert store.get_seed(conn, "nohead") is None           # ... and NO seed written (not guessed)
    conn.close()


# --------- REGRESSION: the origin is targeted BY HEADING, not lifted from the first H2 (a hook/problem)


def test_backfill_origin_targets_origin_heading_not_first_h2(tmp_path):
    # rejog-core's dive opens with "## The Problem" and puts "## The Origin" SECOND. The backfill must
    # lift the ORIGIN section, never the first H2 - lifting the problem statement would make it the
    # "only admissible origin" fed to every future draft.
    conn, cfg = _setup_backfill(tmp_path)
    deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    origin = store.get_seed(conn, "rejog-core")["origin_note"]
    assert "weekend hack" in origin                          # the ORIGIN section's prose ...
    assert "context engine" not in origin                   # ... NOT the leading "## The Problem" hook
    assert "The Problem" not in origin and "The Origin" not in origin  # no heading line leaked in
    conn.close()


# --------- HYBRID: with no origin-titled heading, the backfill falls back to the first H2 (site rule)


def test_backfill_no_origin_heading_falls_back_to_first_h2(tmp_path):
    # "problemfirst" has "## The Premise" + "## Current Status" and NO origin-titled section. By site
    # convention the first H2 IS the origin, so the backfill FALLS BACK to it and seeds the project
    # (the origin-titled match only OVERRIDES this fallback; it does not replace it).
    conn, cfg = _setup_backfill(tmp_path)
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    assert "problemfirst" in summary["seeded"]              # seeded via the first-H2 fallback
    origin = store.get_seed(conn, "problemfirst")["origin_note"]
    assert "no easy way to do the thing" in origin          # the first H2's prose, verbatim
    assert "The Premise" not in origin                      # heading line not part of the prose
    conn.close()


# --------------------------- AC: visibility is conservative (clear -> class, ambiguous -> UNSET)


def test_backfill_visibility_is_conservative(tmp_path):
    conn, cfg = _setup_backfill(tmp_path)
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    assert store.get_seed(conn, "rejog-core")["visibility"] == "private-active"
    assert store.get_seed(conn, "theimagedepot")["visibility"] == "backlog"
    # an AMBIGUOUS "Active." framing is left UNSET (NULL), not guessed at.
    assert store.get_seed(conn, "codenoscopy")["visibility"] is None
    assert "codenoscopy" in summary["visibility_unset"]
    conn.close()


# --------------------------- AC: a hand-edited (newer) seed survives a re-run


def test_backfill_does_not_overwrite_a_hand_edited_seed(tmp_path):
    conn, cfg = _setup_backfill(tmp_path)
    deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    # simulate a hand edit: the CLI stamps updated_utc=now(), strictly newer than the dive date.
    store.upsert_seed(conn, "solarseed", visibility="public-live",
                      origin_note="HAND EDITED ORIGIN", must_include="keep me",
                      updated_utc="2030-01-01T00:00:00+00:00")
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    seed = store.get_seed(conn, "solarseed")
    assert seed["origin_note"] == "HAND EDITED ORIGIN"      # the hand edit survived
    assert seed["must_include"] == "keep me"
    assert "solarseed" in summary["skipped_newer"]
    conn.close()


# --------------------------- data safety: writing over an OLDER seed preserves its steering columns


def test_backfill_preserves_must_include_over_an_older_seed(tmp_path):
    conn, cfg = _setup_backfill(tmp_path)
    # an OLDER seed (2020) with operator-owned steering columns the backfill must not null out.
    store.upsert_seed(conn, "solarseed", visibility=None, origin_note="stale placeholder",
                      must_include="PRESERVE ME", must_avoid="avoid this",
                      updated_utc="2020-01-01T00:00:00+00:00")
    deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    seed = store.get_seed(conn, "solarseed")
    assert "cabin" in seed["origin_note"]                   # origin refreshed from the dive...
    assert seed["must_include"] == "PRESERVE ME"            # ... but the steering columns preserved
    assert seed["must_avoid"] == "avoid this"
    conn.close()


# --------------------------- AC: a plain re-run is idempotent (no drift)


def test_backfill_is_idempotent(tmp_path):
    conn, cfg = _setup_backfill(tmp_path)
    deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    slugs = ("solarseed", "rejog-core", "theimagedepot", "codenoscopy")
    first = {s: store.get_seed(conn, s) for s in slugs}
    summary2 = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    second = {s: store.get_seed(conn, s) for s in slugs}
    assert first == second                                  # identical content on a plain re-run
    # the stamp is the stable dive date, so a re-run re-writes the identical value (not "newer").
    assert "solarseed" in summary2["seeded"]
    assert summary2["skipped_newer"] == []
    conn.close()


# --------------------------- mapped but no harvested dive: neither seeded nor an error


def test_backfill_mapped_but_no_dive_is_not_an_error(tmp_path):
    conn = _backfill_db(tmp_path)
    conn.commit()
    # mapped, but the dive_mdx path was never harvested -> no_dive, no seed, no crash.
    cfg = {"site_content": {"site_project": "throughlinetech-site",
                            "projects": [{"project_slug": "ghost", "dive_mdx": "missing.mdx"}]}}
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg=cfg)
    assert summary["no_dive"] == ["ghost"]
    assert summary["seeded"] == []
    assert store.get_seed(conn, "ghost") is None
    conn.close()


# --------------------------- no [site_content] config at all -> empty summary, no crash


def test_backfill_no_site_content_config_is_empty(tmp_path):
    conn = _db(tmp_path)
    summary = deep_dive.backfill_seeds_from_dives(conn, cfg={})
    assert summary == {"seeded": [], "skipped_newer": [], "no_origin": [],
                       "no_dive": [], "visibility_unset": [], "errors": []}
    conn.close()
