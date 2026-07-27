"""3.2 - worklog CLI (docs/WORKFLOW.md Section 7): golden-output regression tests.

Fixture style follows tests/test_query.py (ticket 17): apply migrations, then hand-insert
authors/repos/commits/tickets/config directly via SQL - no seed()/worklog.toml involved, so
the numbers are fixed regardless of config edits. The fixture data below is deliberately
chosen so every derived fraction (commit-share, active-day-share, hours blend) is a clean
decimal (thirds are avoided) - this is what makes exact-string golden assertions possible
without the strings rotting from floating-point noise.

CLI invocation under test: `cli.main([...])` called directly in-process (not via subprocess) -
this is the "invoke the CLI's argv-parsing + dispatch function directly in-process" option the
ticket calls out as acceptable, and is far faster/simpler than shelling out to
`python -m worklog.cli` per test. Output is captured with pytest's `capsys` fixture.
"""

import json
import pathlib
import re

from worklog import cli
from worklog import db as dbmod


# --------------------------------------------------------------------------- fixture

def _insert_commit(conn, sha, repo, email, date_local, subject="", authored_utc=None,
                    ins=1, dele=0, machines=()):
    authored_utc = authored_utc or (date_local + "T12:00:00+00:00")
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, authored_date_local, authored_utc, "
        "subject, is_merge, insertions, deletions) VALUES (?,?,?,?,?,?,0,?,?)",
        (sha, repo, email, date_local, authored_utc, subject, ins, dele),
    )
    for m in machines:
        conn.execute("INSERT INTO commit_machines(sha, machine) VALUES (?,?)", (sha, m))


def _insert_ticket(conn, ticket_id, project_slug, identifier, title, state="Todo",
                    completed_utc=None, updated_utc="2026-02-01T00:00:00+00:00"):
    conn.execute(
        "INSERT INTO plane_tickets(id, project, identifier, title, state, project_slug, "
        "updated_utc, completed_utc) VALUES (?,?,?,?,?,?,?,?)",
        (ticket_id, project_slug, identifier, title, state, project_slug, updated_utc, completed_utc),
    )


def _fixture_db(tmp_path):
    """pA/pB over 2026-02-02..03: 2 projects, 2 active days, clean commit/active-day shares.

    pA: 3 commits (2 on 02-02, 1 on 02-03), churn 20, machines dev-windows+dev-mac on the 02-02 pair.
    pB: 2 commits (1 on 02-02, 1 on 02-03), churn 20.
    Shares: commits pA 3/5=0.6, pB 2/5=0.4 (clean); active_days pA 2, pB 2, sum 4 -> 0.5/0.5
    (clean). blend pA = 0.6*0.6 + 0.4*0.5 = 0.56; blend pB = 0.6*0.4 + 0.4*0.5 = 0.44.
    month_active_days = 2 (only 02-02/02-03 exist) -> month_hours = 2*10.0 = 20.0;
    hours pA = 20*0.56 = 11.2, hours pB = 20*0.44 = 8.8 (sums to the month total exactly).
    """
    conn = dbmod.connect(tmp_path / "cli.db")
    dbmod.apply_migrations(conn)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@freepdx.com','Dan',1);
        INSERT INTO repos(repo_id, project_slug, family, is_excluded) VALUES
          ('r_a','pA','famA',0),
          ('r_b','pB','famB',0);
        INSERT INTO config(key, value) VALUES ('hours_factor.2026-02','10.0');
        """
    )
    _insert_commit(conn, "a1", "r_a", "dan@freepdx.com", "2026-02-02",
                    subject="pA: alpha work", authored_utc="2026-02-02T09:00:00+00:00",
                    ins=5, dele=0, machines=("dev-windows",))
    _insert_commit(conn, "a2", "r_a", "dan@freepdx.com", "2026-02-02",
                    subject="pA: alpha more", authored_utc="2026-02-02T15:00:00+00:00",
                    ins=5, dele=0, machines=("dev-mac",))
    _insert_commit(conn, "a3", "r_a", "dan@freepdx.com", "2026-02-03",
                    subject="pA: beta work", authored_utc="2026-02-03T09:00:00+00:00",
                    ins=10, dele=0)
    _insert_commit(conn, "b1", "r_b", "dan@freepdx.com", "2026-02-02",
                    subject="pB: gamma work", authored_utc="2026-02-02T10:00:00+00:00",
                    ins=5, dele=5)
    _insert_commit(conn, "b2", "r_b", "dan@freepdx.com", "2026-02-03",
                    subject="pB: delta work", authored_utc="2026-02-03T10:00:00+00:00",
                    ins=5, dele=5)

    _insert_ticket(conn, "T1", "pA", "PA-1", "pA ticket one", state="Todo", completed_utc=None)
    _insert_ticket(conn, "T2", "pA", "PA-2", "pA ticket two done", state="Done",
                    completed_utc="2026-02-05T00:00:00+00:00", updated_utc="2026-02-05T00:00:00+00:00")
    _insert_ticket(conn, "T3", "pB", "PB-1", "pB ticket one", state="Todo", completed_utc=None)
    conn.commit()
    conn.close()
    return tmp_path / "cli.db"


def _run(db_path, argv, capsys):
    rc = cli.main(["--db", str(db_path), *argv])
    return rc, capsys.readouterr().out


# ------------------------------------------------------------------------------- recent()

EXPECTED_RECENT_TABLE = (
    'PROJECT_SLUG  ACTIVE_DAYS  COMMITS  CHURN  OPEN_TICKETS  TOP_SUBJECTS\n'
    '------------  -----------  -------  -----  ------------  ---------------------------------------------\n'
    'pA            2            3        20     1             pA: beta work; pA: alpha more; pA: alpha work\n'
    'pB            2            2        20     1             pB: delta work; pB: gamma work\n'
)

EXPECTED_RECENT_JSON = (
    '[\n'
    '  {\n'
    '    "project_slug": "pA",\n'
    '    "commits": 3,\n'
    '    "churn": 20,\n'
    '    "active_days": 2,\n'
    '    "top_subjects": [\n'
    '      "pA: beta work",\n'
    '      "pA: alpha more",\n'
    '      "pA: alpha work"\n'
    '    ],\n'
    '    "open_tickets": 1\n'
    '  },\n'
    '  {\n'
    '    "project_slug": "pB",\n'
    '    "commits": 2,\n'
    '    "churn": 20,\n'
    '    "active_days": 2,\n'
    '    "top_subjects": [\n'
    '      "pB: delta work",\n'
    '      "pB: gamma work"\n'
    '    ],\n'
    '    "open_tickets": 1\n'
    '  }\n'
    ']\n'
)


def test_recent_table_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["recent", "--days", "14"], capsys)
    assert rc == 0
    assert out == EXPECTED_RECENT_TABLE


def test_recent_json_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["recent", "--days", "14", "--json"], capsys)
    assert rc == 0
    assert out == EXPECTED_RECENT_JSON
    assert json.loads(out) == json.loads(EXPECTED_RECENT_JSON)  # belt-and-suspenders


def test_recent_author_flag_end_to_end(tmp_path, capsys):
    """CLI-level coverage for the non-Dan author path (Phase 3 audit follow-up); the
    substring-match + hygiene-filter behavior itself is unit-tested in test_query.py."""
    db_path = _fixture_db(tmp_path)
    conn = dbmod.connect(db_path)
    _insert_commit(conn, "e1", "r_a", "collaborator@example.com", "2026-02-02",
                    subject="pA: collaborator change", authored_utc="2026-02-02T12:00:00+00:00",
                    ins=1, dele=0)
    conn.commit()
    conn.close()
    rc, out = _run(db_path, ["recent", "--days", "14", "--author", "collaborator", "--json"], capsys)
    assert rc == 0
    data = json.loads(out)
    assert [r["project_slug"] for r in data] == ["pA"]
    assert data[0]["commits"] == 1


def test_recent_warns_on_stderr_when_data_is_stale(tmp_path, capsys):
    """Phase 3 audit follow-up: recent()'s window is anchored to the data, not wall-clock
    now, so a stalled harvest should surface a staleness signal rather than stay silent."""
    import datetime as _dt

    db_path = _fixture_db(tmp_path)  # max authored_date_local is 2026-02-03
    conn = dbmod.connect(db_path)
    cli._warn_if_stale(conn, today=_dt.date(2026, 6, 1))
    conn.close()
    err = capsys.readouterr().err
    assert "most recent harvested commit is" in err
    assert "2026-02-03" in err


def test_recent_no_stale_warning_when_data_is_fresh(tmp_path, capsys):
    import datetime as _dt

    db_path = _fixture_db(tmp_path)  # max authored_date_local is 2026-02-03
    conn = dbmod.connect(db_path)
    cli._warn_if_stale(conn, today=_dt.date(2026, 2, 4))  # 1 day later, under the threshold
    conn.close()
    assert capsys.readouterr().err == ""


# ------------------------------------------------------------------------------ project()

EXPECTED_PROJECT_TABLE = (
    'project: pA (by=month)\n'
    '\n'
    'BUCKET   COMMITS  CHURN  ACTIVE_DAYS  HOURS\n'
    '-------  -------  -----  -----------  -----\n'
    '2026-02  3        20     2            11.2\n'
    '\n'
    'tickets:\n'
    'ID  IDENTIFIER  TITLE               STATE  COMPLETED_UTC\n'
    '--  ----------  ------------------  -----  -------------------------\n'
    'T1  PA-1        pA ticket one       Todo\n'
    'T2  PA-2        pA ticket two done  Done   2026-02-05T00:00:00+00:00\n'
    '\n'
    'machines: dev-mac, dev-windows\n'
)

EXPECTED_PROJECT_JSON = (
    '{\n'
    '  "project_slug": "pA",\n'
    '  "by": "month",\n'
    '  "buckets": [\n'
    '    {\n'
    '      "bucket": "2026-02",\n'
    '      "commits": 3,\n'
    '      "churn": 20,\n'
    '      "active_days": 2,\n'
    '      "hours": 11.200000000000001\n'
    '    }\n'
    '  ],\n'
    '  "tickets": [\n'
    '    {\n'
    '      "id": "T1",\n'
    '      "project": "pA",\n'
    '      "identifier": "PA-1",\n'
    '      "title": "pA ticket one",\n'
    '      "state": "Todo",\n'
    '      "priority": null,\n'
    '      "assignee": null,\n'
    '      "estimate": null,\n'
    '      "created_utc": null,\n'
    '      "updated_utc": "2026-02-01T00:00:00+00:00",\n'
    '      "completed_utc": null,\n'
    '      "url": null,\n'
    '      "project_slug": "pA",\n'
    '      "description": null\n'
    '    },\n'
    '    {\n'
    '      "id": "T2",\n'
    '      "project": "pA",\n'
    '      "identifier": "PA-2",\n'
    '      "title": "pA ticket two done",\n'
    '      "state": "Done",\n'
    '      "priority": null,\n'
    '      "assignee": null,\n'
    '      "estimate": null,\n'
    '      "created_utc": null,\n'
    '      "updated_utc": "2026-02-05T00:00:00+00:00",\n'
    '      "completed_utc": "2026-02-05T00:00:00+00:00",\n'
    '      "url": null,\n'
    '      "project_slug": "pA",\n'
    '      "description": null\n'
    '    }\n'
    '  ],\n'
    '  "machines": [\n'
    '    "dev-mac",\n'
    '    "dev-windows"\n'
    '  ]\n'
    '}\n'
)


def test_project_table_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["project", "pA", "--by", "month"], capsys)
    assert rc == 0
    assert out == EXPECTED_PROJECT_TABLE


def test_project_json_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["project", "pA", "--by", "month", "--json"], capsys)
    assert rc == 0
    assert out == EXPECTED_PROJECT_JSON


# -------------------------------------------------------------------------- simultaneous()

EXPECTED_SIMULTANEOUS_TABLE = (
    'simultaneous (by=month)\n'
    '\n'
    'bucket 2026-02 (total_commits=5)\n'
    'PROJECT_SLUG  COMMITS  CHURN  ACTIVE_DAYS  SHARE\n'
    '------------  -------  -----  -----------  -----\n'
    'pA            3        20     2            0.6\n'
    'pB            2        20     2            0.4\n'
    '\n'
    'cooccurrence:\n'
    'PROJECT_A  PROJECT_B  SHARED_ACTIVE_DAYS\n'
    '---------  ---------  ------------------\n'
    'pA         pB         2\n'
)

EXPECTED_SIMULTANEOUS_JSON = (
    '{\n'
    '  "by": "month",\n'
    '  "buckets": [\n'
    '    {\n'
    '      "bucket": "2026-02",\n'
    '      "total_commits": 5,\n'
    '      "projects": [\n'
    '        {\n'
    '          "project_slug": "pA",\n'
    '          "commits": 3,\n'
    '          "churn": 20,\n'
    '          "active_days": 2,\n'
    '          "share": 0.6\n'
    '        },\n'
    '        {\n'
    '          "project_slug": "pB",\n'
    '          "commits": 2,\n'
    '          "churn": 20,\n'
    '          "active_days": 2,\n'
    '          "share": 0.4\n'
    '        }\n'
    '      ]\n'
    '    }\n'
    '  ],\n'
    '  "cooccurrence": [\n'
    '    {\n'
    '      "project_a": "pA",\n'
    '      "project_b": "pB",\n'
    '      "shared_active_days": 2\n'
    '    }\n'
    '  ]\n'
    '}\n'
)


def test_simultaneous_table_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["simultaneous", "--by", "month"], capsys)
    assert rc == 0
    assert out == EXPECTED_SIMULTANEOUS_TABLE


def test_simultaneous_json_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["simultaneous", "--by", "month", "--json"], capsys)
    assert rc == 0
    assert out == EXPECTED_SIMULTANEOUS_JSON


# --------------------------------------------------------------------------------- hours()

EXPECTED_HOURS_TABLE = (
    'MONTH    PROJECT_SLUG  COMMITS  ACTIVE_DAYS  MONTH_ACTIVE_DAYS  FACTOR  MONTH_HOURS  BLEND  HOURS\n'
    '-------  ------------  -------  -----------  -----------------  ------  -----------  -----  -----\n'
    '2026-02  pA            3        2            2                  10      20           0.56   11.2\n'
    '2026-02  pB            2        2            2                  10      20           0.44   8.8\n'
)

EXPECTED_HOURS_JSON = (
    '[\n'
    '  {\n'
    '    "month": "2026-02",\n'
    '    "project_slug": "pA",\n'
    '    "commits": 3,\n'
    '    "active_days": 2,\n'
    '    "month_active_days": 2,\n'
    '    "factor": 10.0,\n'
    '    "month_hours": 20.0,\n'
    '    "blend": 0.56,\n'
    '    "hours": 11.200000000000001\n'
    '  },\n'
    '  {\n'
    '    "month": "2026-02",\n'
    '    "project_slug": "pB",\n'
    '    "commits": 2,\n'
    '    "active_days": 2,\n'
    '    "month_active_days": 2,\n'
    '    "factor": 10.0,\n'
    '    "month_hours": 20.0,\n'
    '    "blend": 0.44,\n'
    '    "hours": 8.8\n'
    '  }\n'
    ']\n'
)


def test_hours_table_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["hours", "--by", "month"], capsys)
    assert rc == 0
    assert out == EXPECTED_HOURS_TABLE


def test_hours_json_golden(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["hours", "--by", "month", "--json"], capsys)
    assert rc == 0
    assert out == EXPECTED_HOURS_JSON


def test_hours_warns_on_stderr_for_month_missing_factor(tmp_path, capsys):
    """Phase 3 audit follow-up: v_hours LEFT JOINs the factor table, so a month with
    commits but no configured hours_factor.YYYY-MM silently carries hours=None - the CLI
    should call that out on stderr rather than leave it silent. stdout is unaffected."""
    db_path = _fixture_db(tmp_path)
    conn = dbmod.connect(db_path)
    _insert_commit(conn, "a4", "r_a", "dan@freepdx.com", "2026-03-01",
                    subject="pA: march work", authored_utc="2026-03-01T09:00:00+00:00",
                    ins=1, dele=0)
    conn.commit()
    conn.close()
    rc = cli.main(["--db", str(db_path), "hours", "--by", "month"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "no hours_factor configured for month(s): 2026-03" in captured.err
    assert "2026-02  pA" in captured.out  # table still renders normally, warning is stderr-only


# ------------------------------------------------------------------------------- timeline()
# Not a golden-output requirement (ticket only requires golden output for recent/project/
# simultaneous/hours) - smoke-tested here for AC1 ("CLI exposes ... timeline").

def test_timeline_json_smoke(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["timeline", "--since", "2026-02-01", "--until", "2026-02-28", "--json"], capsys)
    assert rc == 0
    rows = json.loads(out)
    buckets = {(r["project_slug"], r["bucket"]) for r in rows}
    assert ("pA", "2026-02-02") in buckets
    assert ("pB", "2026-02-03") in buckets


def test_timeline_table_smoke(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["timeline"], capsys)
    assert rc == 0
    assert "PROJECT_SLUG" in out
    assert "pA" in out and "pB" in out


# --------------------------------------------------------------------------------- search()
# Not a golden-output requirement - smoke-tested here for AC1 ("CLI exposes ... search").

def test_search_json_smoke(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["search", "beta", "--json"], capsys)
    assert rc == 0
    result = json.loads(out)
    assert {c["sha"] for c in result["commits"]} == {"a3"}
    assert result["tickets"] == []


def test_search_table_smoke(tmp_path, capsys):
    db_path = _fixture_db(tmp_path)
    rc, out = _run(db_path, ["search", "ticket"], capsys)
    assert rc == 0
    assert "commits:" in out
    assert "tickets:" in out
    assert "PA-1" in out and "PB-1" in out


# ------------------------------------------------------------------------------- harvest()
# harvest is an action, not a query - no golden output, but --sources/--machines parsing and
# pass-through to the underlying harvester main()s is exercised with stub modules standing in
# for the real (network-hitting) harvesters, following the same "inject a fake instead of
# hitting the real transport" spirit as tests/test_harvest_github.py / test_harvest_plane.py's
# FakeGitHub/FakePlane (those fake the fetch_json transport layer; here the seam is each
# harvester module's own main(argv), since that is the only importable entrypoint the four
# harvesters expose - see worklog/cli.py's module docstring / ticket body).

class _FakeHarvesterModule:
    def __init__(self, rc=0):
        self.calls: list[list[str]] = []
        self.rc = rc

    def main(self, argv):
        self.calls.append(list(argv))
        return self.rc


def _patch_all_sources(monkeypatch):
    fakes = {name: _FakeHarvesterModule() for name in cli.ALL_SOURCES}
    for name, fake in fakes.items():
        monkeypatch.setitem(cli._SOURCE_MODULES, name, fake)
    return fakes


def test_harvest_default_sources_runs_all_four(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)

    rc = cli.main(["--db", str(db_path), "harvest"])

    assert rc == 0
    for name in cli.ALL_SOURCES:
        assert fakes[name].calls == [[str(db_path)]]


def test_harvest_sources_git_expands_to_mirror_and_ssh_only(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)

    rc = cli.main(["--db", str(db_path), "harvest", "--sources", "git"])

    assert rc == 0
    assert fakes["git_mirror"].calls == [[str(db_path)]]
    assert fakes["git_ssh"].calls == [[str(db_path)]]
    assert fakes["github"].calls == []
    assert fakes["plane"].calls == []


def test_harvest_sources_plane_github_excludes_git(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)

    rc = cli.main(["--db", str(db_path), "harvest", "--sources", "plane,github"])

    assert rc == 0
    assert fakes["git_mirror"].calls == []
    assert fakes["git_ssh"].calls == []
    assert fakes["github"].calls == [[str(db_path)]]
    assert fakes["plane"].calls == [[str(db_path)]]


def test_harvest_full_flag_forwarded_except_to_git_ssh(tmp_path, monkeypatch):
    """git_ssh's real main() has no --full flag (see worklog/harvest_git_ssh.py) - forwarding
    --full to it would make its own argparse fail with "unrecognized arguments"."""
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)

    rc = cli.main(["--db", str(db_path), "harvest", "--full"])

    assert rc == 0
    assert fakes["git_mirror"].calls == [[str(db_path), "--full"]]
    assert fakes["git_ssh"].calls == [[str(db_path)]]
    assert fakes["github"].calls == [[str(db_path), "--full"]]
    assert fakes["plane"].calls == [[str(db_path), "--full"]]


def test_harvest_machines_passed_through_to_git_ssh_only(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)

    rc = cli.main(["--db", str(db_path), "harvest", "--sources", "git",
                   "--machines", "dev-windows,dev-mac"])

    assert rc == 0
    assert fakes["git_mirror"].calls == [[str(db_path)]]
    assert fakes["git_ssh"].calls == [[str(db_path), "--machine", "dev-windows", "--machine", "dev-mac"]]


def test_harvest_unknown_source_is_a_clean_error(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)

    rc = cli.main(["--db", str(db_path), "harvest", "--sources", "svn"])

    assert rc == 2
    assert all(fake.calls == [] for fake in fakes.values())  # nothing ran
    out = capsys.readouterr().out
    assert "unknown harvest source" in out


def test_harvest_nonzero_exit_when_a_source_fails(tmp_path, monkeypatch):
    db_path = tmp_path / "h.db"
    fakes = _patch_all_sources(monkeypatch)
    fakes["github"].rc = 1

    rc = cli.main(["--db", str(db_path), "harvest", "--sources", "github,plane"])

    assert rc == 1


# ===================================================================== deep-dive (brief 07)
# The deep-dive verb wired to the CLI (worklog/deep_dive.py briefs 01-06). Fixture mirrors the
# brief-04 corpus in tests/test_deep_dive.py minimally (project pA + repo + repo_files + a commit +
# a baseline project_profiles row + a deep_dive_seeds row), so recon/draft have real input. The
# api-router transport is patched MODULE-QUALIFIED on report_agent per the brief recipe - deep_dive
# calls report_agent._resolve_router / _dispatch qualified, so patching those makes the REAL
# draft/revise produce deterministic prose with NO network. All dash chars stay referenced by escape
# (chr(0x2014)) so this file remains pure ASCII.

from worklog import report_agent  # noqa: E402 - imported here beside the deep-dive tests that use it

_DD_PROFILE_MD = (
    "## Project Alpha - baseline profile\n"
    "\n"
    "- **Languages:** Python (12), JavaScript (3)\n"
    "\n"
    "Alpha is a developer-tooling CLI with a small web API.\n"
)

_DD_COVERAGE = {
    "readme_found": True,
    "docs_count": 1,
    "manifests_found": ["requirements.txt"],
    "commit_bodies": True,
    "file_source": "mirror",
}

# A LINT-CLEAN dive: both required H2 sections, no em-dash/ZRT/banned word/number. No trailing
# whitespace so the dispatch path's .strip() is a no-op and stdout == this text + one newline.
_DD_CLEAN_DIVE = (
    "I built Project Alpha to scratch my own itch.\n\n"
    "## Origin\n\n"
    "It started as a quick tool for my own workflow.\n\n"
    "## Throughline\n\n"
    "It connects to the larger body of work on this site.\n\n"
    "## Current Status\n\n"
    "Public and live today."
)

# The same dive but with an em-dash in the opening: one residual FAIL after the single repair.
_DD_DIRTY_DIVE = (
    "I built Project Alpha " + chr(0x2014) + " a small tool.\n\n"
    "## Throughline\n\n"
    "It connects to the larger body of work.\n\n"
    "## Current Status\n\n"
    "Public and live today."
)


def _seed_dive_db(tmp_path):
    """A minimal single-project corpus for the deep-dive CLI. Returns the db PATH (the CLI opens
    its own connection); the row/seed assertions below re-open the file."""
    conn = dbmod.connect(tmp_path / "dive.db")
    dbmod.apply_migrations(conn)
    conn.execute("INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@x','Dan',1)")
    conn.execute(
        "INSERT INTO projects(project_slug, display_name, domain, status) VALUES "
        "('pA','Project Alpha','tooling','active')"
    )
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, primary_language, canonical_name, "
        "github_full_name, remote_url, is_excluded) VALUES "
        "('r_a','pA','Python','dan/alpha','dan/alpha','https://github.com/dan/alpha',0)"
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
    conn.execute(
        "INSERT INTO project_profiles(project_slug, generated_utc, corpus_fingerprint, "
        "profile_md, sources_json, coverage_json) VALUES (?,?,?,?,?,?)",
        ("pA", "2026-03-06T00:00:00+00:00", "fp-x", _DD_PROFILE_MD,
         json.dumps(["README.md"]), json.dumps(_DD_COVERAGE)),
    )
    conn.execute(
        "INSERT INTO deep_dive_seeds(project_slug, visibility, origin_note, must_include, "
        "must_avoid, updated_utc) VALUES (?,?,?,?,?,?)",
        ("pA", "public-live", "Started as a scratch tool for my own workflow.", None, None,
         "2026-03-06T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()
    return tmp_path / "dive.db"


def _patch_transport(monkeypatch, text):
    """Force the REAL draft/revise to produce `text` deterministically (no network) by patching the
    module-qualified transport report_agent._resolve_router / _dispatch that deep_dive calls."""
    monkeypatch.setattr(report_agent, "_resolve_router",
                        lambda u, k, t, e: ("http://fake", "key", "smart"))
    monkeypatch.setattr(report_agent, "_dispatch", lambda system, content, **kw: text)


def _patch_no_router(monkeypatch):
    """Force NO router to resolve (deterministic, no network on any machine): the prose half never
    dispatches, so draft degrades to no prose and recon returns its deterministic half only."""
    monkeypatch.setattr(report_agent, "_resolve_router", lambda u, k, t, e: (None, None, "smart"))


def _dd_count(db_path, kind):
    conn = dbmod.connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM deep_dives WHERE project_slug='pA' AND kind=?", (kind,)
        ).fetchone()[0]
    finally:
        conn.close()


# --------------------------- AC: recon prints a recon and stores a kind="recon" row (no router)


def test_deep_dive_recon_prints_and_stores_recon_row(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_no_router(monkeypatch)  # deterministic half only; recon needs no router
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--recon"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip()             # a non-empty recon card
    assert "recon:" in out
    assert _dd_count(db_path, "recon") == 1


# --------------------------- AC (ticket 72): --recon --reuse pulls the STORED recon, no dispatch


def test_deep_dive_recon_reuse_pulls_stored_recon_without_a_new_row(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_no_router(monkeypatch)
    cli.main(["--db", str(db_path), "deep-dive", "pA", "--recon"])  # stores one recon row
    capsys.readouterr()
    assert _dd_count(db_path, "recon") == 1

    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--recon", "--reuse"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "recon:" in out
    assert "stored" in out                      # the header flags it as a reused (stored) recon
    assert _dd_count(db_path, "recon") == 1     # reuse did NOT run a fresh recon / write a row


def test_deep_dive_recon_reuse_falls_back_to_fresh_when_none_stored(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_no_router(monkeypatch)
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--recon", "--reuse"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "no stored recon" in captured.err    # the fallback note goes to stderr
    assert "recon:" in captured.out             # a fresh recon was produced anyway
    assert _dd_count(db_path, "recon") == 1      # and stored


# --------------------------- AC: a draft prints the markdown ALONE and stores a kind="draft" row


def test_deep_dive_draft_prints_markdown_and_stores_draft_row(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_CLEAN_DIVE)
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--length", "short",
                   "--steer", "keep it tight"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == _DD_CLEAN_DIVE + "\n"   # the canned markdown, alone, on stdout
    assert _dd_count(db_path, "draft") == 1


# --------------------------- AC: revise stores a kind="revision" row whose parent_id is the draft


def test_deep_dive_revise_stores_revision_with_parent_id(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_CLEAN_DIVE)
    assert cli.main(["--db", str(db_path), "deep-dive", "pA", "--steer", "v1"]) == 0
    capsys.readouterr()
    conn = dbmod.connect(db_path)
    draft_id = conn.execute("SELECT id FROM deep_dives WHERE kind='draft'").fetchone()[0]
    conn.close()

    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--revise", str(draft_id),
                   "--steer", "make it shorter"])
    assert rc == 0
    conn = dbmod.connect(db_path)
    row = conn.execute("SELECT kind, parent_id FROM deep_dives WHERE kind='revision'").fetchone()
    conn.close()
    assert row["kind"] == "revision"
    assert row["parent_id"] == draft_id


# --------------------------- AC: `deep-dive seed <slug> --origin` round-trips through the read path


def test_deep_dive_seed_round_trips_origin(tmp_path, capsys):
    db_path = _seed_dive_db(tmp_path)
    rc = cli.main(["--db", str(db_path), "deep-dive", "seed", "pA",
                   "--origin", "Round-trip origin story", "--visibility", "public-live"])
    out_write = capsys.readouterr().out
    assert rc == 0
    assert "Round-trip origin story" in out_write     # WRITE path reads it back and prints it

    rc2 = cli.main(["--db", str(db_path), "deep-dive", "seed", "pA"])
    out_read = capsys.readouterr().out
    assert rc2 == 0
    assert "Round-trip origin story" in out_read       # a follow-up READ shows the stored origin


def test_deep_dive_seed_without_slug_is_a_clean_error(tmp_path, capsys):
    db_path = _seed_dive_db(tmp_path)
    rc = cli.main(["--db", str(db_path), "deep-dive", "seed"])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""                          # nothing on stdout
    assert "needs a project slug" in captured.err


# --------------------------- AC: lint violations to STDERR, markdown ALONE to STDOUT


def test_deep_dive_draft_lint_to_stderr_markdown_to_stdout(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_DIRTY_DIVE)  # an em-dash survives the single repair
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--steer", "x"])
    captured = capsys.readouterr()
    assert rc == 0
    # the residual violation is surfaced on STDERR ...
    assert "lint fail em-dash" in captured.err
    # ... and stdout is ONLY the markdown - no lint text leaked onto stdout.
    assert captured.out == _DD_DIRTY_DIVE + "\n"
    assert "lint" not in captured.out


# --------------------------- AC: an unreachable api-router degrades with a note and exits non-zero


def test_deep_dive_draft_router_down_degrades_nonzero_no_traceback(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_no_router(monkeypatch)  # the router never resolves -> no prose
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--steer", "x"])
    captured = capsys.readouterr()
    assert rc == 1                                     # NON-ZERO
    assert captured.out == ""                          # no artifact on stdout
    assert "unavailable" in captured.err               # the degradation note
    assert "Traceback" not in captured.err             # no traceback
    assert _dd_count(db_path, "draft") == 1            # the row is still written


def test_deep_dive_draft_timeout_reports_timeout_not_config(tmp_path, capsys, monkeypatch):
    # Ticket 73: the router IS configured (a url resolves) but the dispatch produces no prose (a
    # timeout). The stderr note must name the non-response, NOT mislabel the router as unconfigured.
    db_path = _seed_dive_db(tmp_path)
    monkeypatch.setattr(report_agent, "_resolve_router",
                        lambda u, k, t, e: ("http://fake", "key", "smart"))
    monkeypatch.setattr(report_agent, "_dispatch", lambda system, content, **kw: None)
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--steer", "x"])
    captured = capsys.readouterr()
    assert rc == 1                                     # still NON-ZERO
    assert captured.out == ""                          # no artifact
    assert "not configured" not in captured.err        # not misdiagnosed as a config problem
    assert "did not respond" in captured.err           # named as a non-response (timeout)
    assert "Traceback" not in captured.err
    assert _dd_count(db_path, "draft") == 1            # the row is still written


def test_deep_dive_draft_json_router_down_still_exits_nonzero(tmp_path, capsys, monkeypatch):
    # --json must still surface router-down via $?: the dict goes to stdout (self-reporting
    # markdown: null) but the degradation note is on stderr and the exit code is NON-ZERO.
    db_path = _seed_dive_db(tmp_path)
    _patch_no_router(monkeypatch)
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--steer", "x", "--json"])
    captured = capsys.readouterr()
    assert rc == 1                                     # NON-ZERO even under --json
    assert '"markdown": null' in captured.out          # the dict still self-reports the miss
    assert "unavailable" in captured.err               # the degradation note on stderr
    assert "Traceback" not in captured.err
    assert _dd_count(db_path, "draft") == 1            # the row is still written


# --------------------------- AC (brief 71): --out to a NON-EXISTENT path writes valid MDX


def test_deep_dive_out_new_path_writes_valid_mdx(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_CLEAN_DIVE)
    target = tmp_path / "export" / "alpha.mdx"           # a not-yet-existing path (parent absent too)
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target)])
    captured = capsys.readouterr()
    assert rc == 0
    assert target.exists()                               # the file was created (parents made)
    content = target.read_text(encoding="utf-8")
    assert content.startswith("---")                     # a valid MDX YAML frontmatter block
    assert "I built Project Alpha" in content            # the generated dive body is present
    assert content.endswith("\n") and not content.endswith("\n\n")  # exactly one trailing newline
    assert captured.out == ""                            # a brand-new export prints NO diff to stdout
    assert "wrote" in captured.err                       # the confirmation goes to stderr, not stdout


# --------------------------- AC (brief 71): --out to an EXISTING path refuses without --force


def test_deep_dive_out_existing_without_force_prints_diff_nonzero(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_CLEAN_DIVE)
    target = tmp_path / "alpha.mdx"
    original = "--- old published content ---\n"
    target.write_text(original, encoding="utf-8")        # a DIFFERENT existing published file
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target)])
    captured = capsys.readouterr()
    assert rc != 0                                       # refuses to overwrite without --force
    assert captured.out.startswith("---")                # a unified diff (its ---/+++ header) on stdout
    assert "@@" in captured.out                          # ... with at least one hunk
    assert "without --force" in captured.err             # the refusal note on stderr
    assert target.read_text(encoding="utf-8") == original  # the target is left UNCHANGED


# --------------------------- AC (brief 71): --out --force overwrites AND still prints the diff


def test_deep_dive_out_force_overwrites_and_prints_diff(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_CLEAN_DIVE)
    target = tmp_path / "alpha.mdx"
    target.write_text("old content that will be replaced\n", encoding="utf-8")
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target), "--force"])
    captured = capsys.readouterr()
    assert rc == 0
    new_content = target.read_text(encoding="utf-8")
    assert new_content.startswith("---")                 # the generated MDX now occupies the target
    assert "I built Project Alpha" in new_content
    assert "old content that will be replaced" not in new_content  # the old body is gone
    assert "@@" in captured.out                          # the diff it APPLIED is still printed to stdout


# --------------------------- AC (brief 71): a dated archive copy is written on overwrite


def test_deep_dive_out_force_writes_dated_archive(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_CLEAN_DIVE)
    # Build the target inside a temp "site repo" so _find_repo_root resolves the root via its .git DIR.
    site = tmp_path / "site"
    (site / ".git").mkdir(parents=True)
    target = site / "src" / "content" / "pages" / "deep-dives" / "alpha.mdx"
    target.parent.mkdir(parents=True)
    old = "OLD superseded dive body\n"
    target.write_text(old, encoding="utf-8")
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target), "--force"])
    assert rc == 0
    capsys.readouterr()
    archives = list((site / "docs").glob("deep-dive-*.md"))  # the archive lands under the repo docs/
    assert len(archives) == 1
    # The name is deep-dive-YYYY-MM-DD-HHMMSS.md, so the archive directory sorts itself chronologically.
    assert re.fullmatch(r"deep-dive-\d{4}-\d{2}-\d{2}-\d{6}\.md", archives[0].name)
    assert archives[0].read_text(encoding="utf-8") == old  # it holds the SUPERSEDED (old) content


# --------------------------- AC (brief 71): same-day regenerations do NOT collapse to one archive


def test_deep_dive_out_force_twice_keeps_both_archives(tmp_path, capsys, monkeypatch):
    # Two --force exports (which, run by a human seconds apart, may share the same calendar day AND
    # second) must each preserve the version they replaced - the archive name must not collide.
    db_path = _seed_dive_db(tmp_path)
    _patch_transport(monkeypatch, _DD_CLEAN_DIVE)
    site = tmp_path / "site"
    (site / ".git").mkdir(parents=True)
    target = site / "deep-dives" / "alpha.mdx"
    target.parent.mkdir(parents=True)
    target.write_text("FIRST superseded body\n", encoding="utf-8")
    assert cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target), "--force"]) == 0
    # The target now holds the generated MDX; overwrite it AGAIN with a second forced export.
    second_old = target.read_text(encoding="utf-8")
    assert cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target), "--force"]) == 0
    capsys.readouterr()
    archives = sorted((site / "docs").glob("deep-dive-*.md"))
    assert len(archives) == 2                                # BOTH superseded versions survive
    bodies = [a.read_text(encoding="utf-8") for a in archives]
    assert "FIRST superseded body\n" in bodies              # the first replaced version ...
    assert second_old in bodies                             # ... and the second, neither overwritten


# --------------------------- AC (brief 71): router-down on --out writes NOTHING (new path not created)


def test_deep_dive_out_router_down_creates_no_file(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_no_router(monkeypatch)                            # no prose -> no dive
    target = tmp_path / "export" / "alpha.mdx"
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target)])
    captured = capsys.readouterr()
    assert rc == 1                                           # non-zero degradation, not a traceback
    assert not target.exists()                               # NOTHING written on router-down
    assert captured.out == ""                                # no diff / no artifact on stdout
    assert "unavailable" in captured.err
    assert "Traceback" not in captured.err


# --------------------------- AC (brief 71): router-down on --out NEVER truncates an existing published file


def test_deep_dive_out_router_down_does_not_truncate_existing(tmp_path, capsys, monkeypatch):
    db_path = _seed_dive_db(tmp_path)
    _patch_no_router(monkeypatch)
    site = tmp_path / "site"
    (site / ".git").mkdir(parents=True)
    target = site / "alpha.mdx"
    published = "the currently PUBLISHED dive that must survive a router-down export\n"
    target.write_text(published, encoding="utf-8")
    # Even with --force, a router-down run must not overwrite or archive - there is no new content.
    rc = cli.main(["--db", str(db_path), "deep-dive", "pA", "--out", str(target), "--force"])
    captured = capsys.readouterr()
    assert rc == 1
    assert target.read_text(encoding="utf-8") == published   # byte-for-byte unchanged (not truncated)
    assert not (site / "docs").exists()                      # no archive written on router-down
    assert captured.out == ""
