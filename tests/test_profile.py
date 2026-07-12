"""7.4 - baseline project profiles (worklog/profile.py).

Fixture built directly via SQL in the style of tests/test_report.py: apply migrations, hand-insert
projects/repos/repo_files/commits. The api-router is exercised with an injected fake `fetch`
(counting calls, like tests/test_report_agent.py) so no network is touched and the fingerprint
idempotence gate can be asserted by call count. The excluded repo (r_ex) proves fork/vendored
files never contribute to the fingerprint or the facts.
"""

import json
import urllib.error

from worklog import db as dbmod
from worklog import profile
from worklog import query
from worklog import report
from worklog import report_agent


def _messages_reply(text):
    """A minimal Anthropic Messages-API response envelope (same as tests/test_report_agent.py)."""
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def _counting_fetch(calls, text="Alpha is a developer-tooling CLI with a web API and a query core."):
    def fake_fetch(url, body, headers, timeout):
        calls.append(body)
        return _messages_reply(text)
    return fake_fetch


def _db(tmp_path):
    conn = dbmod.connect(tmp_path / "profile.db")
    dbmod.apply_migrations(conn)
    return conn


def _seed_project(conn, slug="pA", readme=True, extra_files=None):
    """One project pA: an active repo r_a (README + manifests + source) and an EXCLUDED repo r_ex
    whose leak.py must never surface, plus one credited commit with a body."""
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
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, primary_language, canonical_name, is_excluded) "
        "VALUES ('r_ex', ?, 'Python', 'dan/alpha-fork', 1)",
        (slug,),
    )
    files = []
    if readme:
        files.append(
            ("r_a", "README.md", "s_readme", "Markdown",
             "Alpha is a worklog tool. Architecture: harvesters plus a query core.", 1)
        )
    files += [
        ("r_a", "requirements.txt", "s_req", "Text", "fastapi==0.1\nuvicorn>=0.2\n# c\npydantic", 0),
        ("r_a", "package.json", "s_pkg", "JSON",
         '{"dependencies":{"react":"^18"},"devDependencies":{"vite":"^5"}}', 0),
        ("r_a", "worklog/cli.py", "s_src", "Python", "print(1)", 0),
        ("r_ex", "leak.py", "s_leak", "Python", "SECRET LEAK MUST NOT APPEAR", 0),
    ]
    files += extra_files or []
    conn.executemany(
        "INSERT INTO repo_files(repo_id, path, blob_sha, lang, content, is_doc) VALUES (?,?,?,?,?,?)",
        files,
    )
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, authored_utc, authored_date_local, "
        "body, is_merge) VALUES ('c1','r_a','dan@x','2026-01-05T00:00:00+00:00','2026-01-05',"
        "'real commit body',0)"
    )
    conn.commit()


# ------------------------------------------------------------------- 1. fingerprint idempotence


def test_fingerprint_idempotence(tmp_path):
    conn = _db(tmp_path)
    _seed_project(conn)
    calls = []
    fetch = _counting_fetch(calls)

    # first encounter -> generated + exactly one api-router dispatch
    assert profile.refresh_profile(conn, "pA", apirouter_url="http://x", fetch=fetch) == "generated"
    assert len(calls) == 1

    # unchanged corpus -> the fingerprint gate short-circuits: no regen, ZERO api-router calls
    assert profile.refresh_profile(conn, "pA", apirouter_url="http://x", fetch=fetch) == "unchanged"
    assert len(calls) == 1

    # a changed blob_sha flips the fingerprint -> regenerate (one more dispatch)
    conn.execute("UPDATE repo_files SET blob_sha='CHANGED' WHERE repo_id='r_a' AND path='README.md'")
    conn.commit()
    assert profile.refresh_profile(conn, "pA", apirouter_url="http://x", fetch=fetch) == "generated"
    assert len(calls) == 2

    # advancing the commit high-water also flips the fingerprint -> regenerate
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, authored_utc, authored_date_local, is_merge) "
        "VALUES ('c2','r_a','dan@x','2026-02-01T00:00:00+00:00','2026-02-01',0)"
    )
    conn.commit()
    assert profile.refresh_profile(conn, "pA", apirouter_url="http://x", fetch=fetch) == "generated"
    assert len(calls) == 3
    conn.close()


def test_refresh_all_summary(tmp_path):
    conn = _db(tmp_path)
    _seed_project(conn)
    calls = []
    first = profile.refresh_all(conn, apirouter_url="http://x", fetch=_counting_fetch(calls))
    assert first == {"generated": 1, "unchanged": 0, "error": 0}
    second = profile.refresh_all(conn, apirouter_url="http://x", fetch=_counting_fetch(calls))
    assert second == {"generated": 0, "unchanged": 1, "error": 0}
    conn.close()


# ------------------------------------------------------------------- 2. deterministic extraction


def test_deterministic_extraction(tmp_path):
    conn = _db(tmp_path)
    extra = [
        ("r_a", "pyproject.toml", "s_py", "TOML",
         '[project]\nname="x"\ndependencies=["httpx>=1","typer"]', 0),
        ("r_a", "Api.csproj", "s_cs", "XML",
         '<Project><PackageReference Include="Serilog" Version="2"/></Project>', 0),
        # a MALFORMED manifest must be swallowed (no raise), still recorded as a found kind
        ("r_a", "sub/package.json", "s_bad", "JSON", "{not valid json", 0),
    ]
    _seed_project(conn, extra_files=extra)
    calls = []
    assert profile.refresh_profile(
        conn, "pA", apirouter_url="http://x", fetch=_counting_fetch(calls)
    ) == "generated"
    prof = query.project_profile(conn, "pA")
    md = prof["profile_md"]

    # parsed key deps across several manifest kinds
    for dep in ("fastapi", "pydantic", "react", "vite", "httpx", "typer", "Serilog"):
        assert dep in md, dep
    # language mix + directory-structure sketch present
    assert "**Languages:**" in md and "Python" in md
    assert "**Structure:**" in md and "worklog/" in md
    # the EXCLUDED repo's file never leaks into the facts
    assert "SECRET LEAK" not in md and "leak.py" not in md
    # the malformed package.json did not raise and is still a found manifest kind
    assert "package.json" in prof["coverage"]["manifests_found"]
    assert "pyproject.toml" in prof["coverage"]["manifests_found"]
    conn.close()


# ------------------------------------------------------------------- 3. router-down degradation


def test_router_down_degradation_never_raises(tmp_path):
    conn = _db(tmp_path)
    _seed_project(conn)

    # (a) no router configured (fetch=None, empty env -> url unset): deterministic half only.
    env = tmp_path / ".env"
    env.write_text("LOCAL_TZ=America/Los_Angeles\n", encoding="utf-8")  # no APIROUTER_URL
    assert profile.refresh_profile(conn, "pA", fetch=None, env_path=str(env)) == "generated"
    prof = query.project_profile(conn, "pA")
    assert "**Languages:**" in prof["profile_md"]  # deterministic facts survive
    assert prof["coverage"]["readme_found"] is True

    # (b) a router that RAISES: still generated with the deterministic half, never raises.
    def boom(url, body, headers, timeout):
        raise urllib.error.URLError("connection refused")

    assert profile.refresh_profile(
        conn, "pA", apirouter_url="http://x", fetch=boom, force=True
    ) == "generated"
    prof2 = query.project_profile(conn, "pA")
    assert "**Languages:**" in prof2["profile_md"]
    conn.close()


# ------------------------------------------------------------------- 4. coverage_json


def test_coverage_records_missing_readme(tmp_path):
    conn = _db(tmp_path)
    _seed_project(conn, readme=False)  # no README -> nothing to distill, deterministic only
    assert profile.refresh_profile(conn, "pA", fetch=None) == "generated"
    prof = query.project_profile(conn, "pA")
    assert prof["coverage"]["readme_found"] is False
    # the report/coverage SAYS what was unavailable rather than fabricating it
    assert "built without README" in prof["profile_md"]
    conn.close()


def test_coverage_records_present_readme_and_sources(tmp_path):
    conn = _db(tmp_path)
    _seed_project(conn, readme=True)
    calls = []
    assert profile.refresh_profile(
        conn, "pA", apirouter_url="http://x", fetch=_counting_fetch(calls)
    ) == "generated"
    prof = query.project_profile(conn, "pA")
    assert prof["coverage"]["readme_found"] is True
    assert prof["coverage"]["docs_count"] >= 1
    assert prof["coverage"]["file_source"] == "mirror"
    # sources_json lists the README actually fed to the distillation model
    sources = json.loads(
        conn.execute("SELECT sources_json FROM project_profiles WHERE project_slug='pA'").fetchone()[0]
    )
    assert "README.md" in sources
    conn.close()


# ------------------------------------------------------------------- 5. build_slice + map header


def test_build_slice_and_map_header_carry_profile(tmp_path):
    conn = _db(tmp_path)
    _seed_project(conn)
    calls = []
    profile.refresh_profile(
        conn, "pA", apirouter_url="http://x",
        fetch=_counting_fetch(calls, text="Alpha's domain is developer tooling; it ships a CLI."),
    )

    sl = report.build_slice(conn, projects=["pA"])
    proj = sl["projects"][0]
    assert proj["profile"] is not None
    assert proj["profile"]["profile_md"].startswith("## Project Alpha")

    content, _ = report_agent._build_map_content(proj, 20000)
    # the profile is in the header, BEFORE the corpus, so it survives corpus truncation
    assert "Baseline profile" in content
    assert "developer tooling" in content  # the distilled prose reached the header
    assert content.index("Baseline profile") < content.index("Corpus (")
    # a compact coverage note tells the model what the profile could/could not be built from
    assert "Profile coverage:" in content
    conn.close()


def test_build_slice_profile_none_when_absent(tmp_path):
    # a project with no generated profile -> build_slice carries profile=None (no regression)
    conn = _db(tmp_path)
    _seed_project(conn)
    sl = report.build_slice(conn, projects=["pA"])
    assert sl["projects"][0]["profile"] is None
    content, _ = report_agent._build_map_content(sl["projects"][0], 20000)
    assert "Baseline profile" not in content  # no profile block injected
    conn.close()
