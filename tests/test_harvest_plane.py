import urllib.error
from urllib.parse import parse_qs, urlparse

from worklog import config as configmod
from worklog import db as dbmod
from worklog import harvest_plane as hp
from worklog import seed as seedmod


def _db(tmp_path):
    cfg = configmod.load()
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, cfg)
    return conn, cfg


def _http_404(url):
    return urllib.error.HTTPError(url, 404, "not found", {}, None)


def _http_403(url):
    return urllib.error.HTTPError(url, 403, "forbidden", {}, None)


class FakePlane:
    """Fake Plane REST transport.

    served_segment selects which work-item path segment this instance serves ('issues' or
    'work-items'); the other 404s, so the harvester's endpoint fallback is exercised.
    activities_available=False makes the activity endpoint 404 (a token API that does not
    expose issue history); comments_available=False does the same for the comments endpoint.
    forbidden_projects are the project ids whose work items 403 (the token is not a member).
    Per-item activity AND comment fetches are counted to prove incremental skip.
    """

    def __init__(self, served_segment="issues", activities_available=True,
                 comments_available=True, forbidden_projects=()):
        self.served_segment = served_segment
        self.activities_available = activities_available
        self.comments_available = comments_available
        self.forbidden_projects = set(forbidden_projects)
        self.tokens = []
        self.work_item_projects = []
        self.activity_calls = {}
        self.comment_calls = {}
        self.projects = [
            {"id": "p-lattice", "name": "Latticeflow", "identifier": "LAT"},
            {"id": "p-throughline", "name": "Throughline", "identifier": "THR"},
        ]
        self.items = {
            "p-lattice": [
                {
                    "id": "i-1",
                    "name": "Build the thing",
                    "sequence_id": 7,
                    "state": {"name": "In Progress"},
                    "priority": "high",
                    "assignees": [{"display_name": "Dan Richardson"}],
                    "estimate_point": 3,
                    "created_at": "2026-07-01T00:00:00Z",
                    "updated_at": "2026-07-02T00:00:00Z",
                    "completed_at": None,
                    # HTML only (no description_stripped) - must be stripped to plain text.
                    "description_html": "<p>Build the <b>thing</b> &amp; ship it</p>",
                },
            ],
            "p-throughline": [
                {
                    "id": "i-2",
                    "name": "Internal worklog ticket",
                    "sequence_id": 8,
                    "state": {"name": "Backlog"},
                    "priority": "medium",
                    "assignees": [],
                    "estimate_point": None,
                    "created_at": "2026-07-03T00:00:00Z",
                    "updated_at": "2026-07-03T01:00:00Z",
                    # description_stripped present - preferred over the (ignored) HTML.
                    "description_html": "<p>ignored</p>",
                    "description_stripped": "Internal note plain",
                },
            ],
        }
        self.activities = {
            "i-1": [
                {
                    "field": "state",
                    "old_value": {"name": "Backlog"},
                    "new_value": {"name": "In Progress"},
                    "actor": {"display_name": "Dan Richardson"},
                    "created_at": "2026-07-02T00:00:00Z",
                },
                {"field": "priority", "old_value": "low", "new_value": "high"},
            ],
            "i-2": [],
        }
        self.comments = {
            "i-1": [
                {
                    # HTML only - must be stripped to plain text.
                    "comment_html": "<p>First <b>comment</b> &amp; note</p>",
                    "actor": {"display_name": "Dan Richardson"},
                    "created_at": "2026-07-02T01:00:00Z",
                },
                {
                    # comment_stripped present - preferred over any HTML.
                    "comment_stripped": "Second comment plain",
                    "actor": {"display_name": "Ada Lovelace"},
                    "created_at": "2026-07-02T02:00:00Z",
                },
            ],
            "i-2": [],
        }

    def _page(self, results):
        return {"next_page_results": False, "next_cursor": "", "results": results}

    def __call__(self, url, token):
        self.tokens.append(token)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        path = parsed.path
        if path == "/api/v1/workspaces/throughline/projects/":
            assert qs["per_page"] == ["100"]
            return self._page(self.projects)
        if path.endswith("/activities/"):
            if not self.activities_available:
                raise _http_404(url)
            item_id = path.split("/")[-3]
            self.activity_calls[item_id] = self.activity_calls.get(item_id, 0) + 1
            return self._page(self.activities[item_id])
        if path.endswith("/comments/"):
            if not self.comments_available:
                raise _http_404(url)
            parts = path.split("/")
            project_id, seg, item_id = parts[-5], parts[-4], parts[-3]
            if seg != self.served_segment:
                raise _http_404(url)  # only the served segment answers comments
            if project_id in self.forbidden_projects:
                raise _http_403(url)
            self.comment_calls[item_id] = self.comment_calls.get(item_id, 0) + 1
            return self._page(self.comments[item_id])
        if path.endswith(f"/{self.served_segment}/"):
            project_id = path.split("/")[-3]
            if project_id in self.forbidden_projects:
                raise _http_403(url)
            self.work_item_projects.append(project_id)
            assert qs["expand"] == ["assignees,state"]
            return self._page(self.items[project_id])
        if path.endswith("/issues/") or path.endswith("/work-items/"):
            raise _http_404(url)  # the segment this instance does NOT serve
        raise AssertionError(f"unexpected Plane URL {url}")


def test_plane_harvest_enumerates_projects_tickets_and_state_events(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakePlane()

    counts = hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
                        fetch_json=fake)

    assert counts == {"projects": 2, "tickets": 2, "events": 1, "comments": 2,
                      "skipped_projects": 0}
    assert set(fake.work_item_projects) == {"p-lattice", "p-throughline"}
    assert set(fake.tokens) == {"token"}

    tickets = {r["identifier"]: r for r in conn.execute(
        "SELECT identifier, title, state, assignee, estimate, project_slug, url "
        "FROM plane_tickets")}
    assert tickets["LAT-7"]["project_slug"] == "latticeflow"
    assert tickets["LAT-7"]["state"] == "In Progress"
    assert tickets["LAT-7"]["assignee"] == "Dan Richardson"
    assert tickets["LAT-7"]["estimate"] == 3.0
    assert tickets["LAT-7"]["url"].endswith("/throughline/projects/p-lattice/issues/7")
    assert tickets["THR-8"]["project_slug"] == "throughline-misc"

    event = conn.execute("SELECT * FROM plane_events").fetchone()
    assert event["ticket_id"] == "i-1"
    assert event["from_state"] == "Backlog"
    assert event["to_state"] == "In Progress"
    assert event["actor"] == "Dan Richardson"
    assert event["at_utc"] == "2026-07-02T00:00:00+00:00"


def test_plane_harvest_is_idempotent_for_tickets_and_events(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakePlane()

    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
               fetch_json=fake)
    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
               fetch_json=fake)

    assert conn.execute("SELECT COUNT(*) FROM plane_tickets").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM plane_events").fetchone()[0] == 1


def test_plane_harvest_falls_back_to_work_items_segment(tmp_path):
    """A Plane instance that only serves /work-items/ (not /issues/) still harvests."""
    conn, cfg = _db(tmp_path)
    fake = FakePlane(served_segment="work-items")

    counts = hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
                        fetch_json=fake)

    assert counts == {"projects": 2, "tickets": 2, "events": 1, "comments": 2,
                      "skipped_projects": 0}
    assert set(fake.work_item_projects) == {"p-lattice", "p-throughline"}


def test_plane_harvest_tolerates_missing_activities_endpoint(tmp_path):
    """A token API that 404s issue activities must not crash - events just stay empty."""
    conn, cfg = _db(tmp_path)
    fake = FakePlane(activities_available=False)

    counts = hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
                        fetch_json=fake)

    assert counts["tickets"] == 2
    assert counts["events"] == 0
    assert conn.execute("SELECT COUNT(*) FROM plane_events").fetchone()[0] == 0


def test_plane_incremental_skips_activities_for_unchanged_tickets(tmp_path):
    conn, cfg = _db(tmp_path)
    fake = FakePlane()

    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)
    assert fake.activity_calls["i-1"] == 1  # fetched on first run

    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)
    assert fake.activity_calls["i-1"] == 1  # unchanged updated_at -> activities skipped

    # --full ignores the high-water and rebuilds every ticket's events.
    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
               fetch_json=fake, full=True)
    assert fake.activity_calls["i-1"] == 2
    assert conn.execute("SELECT COUNT(*) FROM plane_events").fetchone()[0] == 1


def test_plane_harvest_skips_forbidden_projects(tmp_path):
    """A project the token is not a member of (work-items 403) is skipped, not fatal."""
    conn, cfg = _db(tmp_path)
    fake = FakePlane(forbidden_projects={"p-lattice"})

    counts = hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
                        fetch_json=fake)

    assert counts["skipped_projects"] == 1
    assert counts["tickets"] == 1  # only p-throughline's accessible ticket
    assert fake.work_item_projects == ["p-throughline"]
    idents = [r[0] for r in conn.execute("SELECT identifier FROM plane_tickets")]
    assert idents == ["THR-8"]


def test_plane_harvest_captures_description_as_plain_text(tmp_path):
    """description is stored as plain text: HTML stripped for i-1, stripped field for i-2."""
    conn, cfg = _db(tmp_path)
    fake = FakePlane()

    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)

    desc = {r["identifier"]: r["description"] for r in conn.execute(
        "SELECT identifier, description FROM plane_tickets")}
    # i-1 has only description_html -> tags removed, entities unescaped, whitespace collapsed.
    assert desc["LAT-7"] == "Build the thing & ship it"
    assert "<" not in desc["LAT-7"]
    # i-2 has description_stripped, which is preferred over its (ignored) HTML.
    assert desc["THR-8"] == "Internal note plain"


def test_plane_harvest_captures_comments_and_is_idempotent(tmp_path):
    """Comments land with body/actor/at_utc; a second harvest does not duplicate them."""
    conn, cfg = _db(tmp_path)
    fake = FakePlane()

    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)

    rows = list(conn.execute(
        "SELECT ticket_id, at_utc, actor, body FROM plane_comments ORDER BY at_utc"))
    assert len(rows) == 2
    assert [r["ticket_id"] for r in rows] == ["i-1", "i-1"]
    # First comment came in as HTML and is stored as plain text.
    assert rows[0]["body"] == "First comment & note"
    assert rows[0]["actor"] == "Dan Richardson"
    assert rows[0]["at_utc"] == "2026-07-02T01:00:00+00:00"
    # Second comment used comment_stripped verbatim.
    assert rows[1]["body"] == "Second comment plain"
    assert rows[1]["actor"] == "Ada Lovelace"

    # Re-harvest: the delete-and-reinsert upsert keeps the row count stable (no duplicates).
    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)
    assert conn.execute("SELECT COUNT(*) FROM plane_comments").fetchone()[0] == 2


def test_plane_incremental_skips_comments_for_unchanged_tickets(tmp_path):
    """Comments share the events expensive-fetch gate: unchanged tickets skip the fetch."""
    conn, cfg = _db(tmp_path)
    fake = FakePlane()

    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)
    assert fake.comment_calls["i-1"] == 1  # fetched on first run

    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)
    assert fake.comment_calls["i-1"] == 1  # unchanged updated_at -> comments skipped

    # A changed ticket (bumped updated_at) re-pulls its comments without a full run.
    fake.items["p-lattice"][0]["updated_at"] = "2026-07-05T00:00:00Z"
    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token", fetch_json=fake)
    assert fake.comment_calls["i-1"] == 2
    assert conn.execute("SELECT COUNT(*) FROM plane_comments").fetchone()[0] == 2

    # --full also re-pulls every ticket's comments regardless of the high-water mark.
    hp.harvest(conn, cfg, "https://plane.example", "throughline", "token",
               fetch_json=fake, full=True)
    assert fake.comment_calls["i-1"] == 3
    assert conn.execute("SELECT COUNT(*) FROM plane_comments").fetchone()[0] == 2
