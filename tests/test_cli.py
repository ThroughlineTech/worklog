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
                    subject="pA: collab change", authored_utc="2026-02-02T12:00:00+00:00",
                    ins=1, dele=0)
    conn.commit()
    conn.close()
    rc, out = _run(db_path, ["recent", "--days", "14", "--author", "collab", "--json"], capsys)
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
    'machines: dev-windows, dev-mac\n'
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
    '    "dev-windows",\n'
    '    "dev-mac"\n'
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
