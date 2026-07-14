"""Deep-dive store helpers (worklog/store.py, Plan A brief 01) + the 0011 migration.

Fixture built directly via SQL in the style of tests/test_profile.py: apply migrations, then
hand-insert rows. conn.row_factory is sqlite3.Row, but every store helper returns plain dicts,
so the assertions here index rows as dicts. The staleness test seeds the minimal
projects/authors/repos/repo_files a project needs for profile.compute_fingerprint to hash, then
mutates a repo_files blob_sha to force the fingerprint to move.
"""

from worklog import db as dbmod
from worklog import profile
from worklog import store


def _db(tmp_path):
    conn = dbmod.connect(tmp_path / "store.db")
    dbmod.apply_migrations(conn)
    return conn


def _seed_corpus(conn, slug="pA"):
    """Minimal projects/authors/repos/repo_files so compute_fingerprint has something to hash.

    Mirrors the minimal seeding in tests/test_profile.py: one primary author, one project, one
    non-excluded repo with a single repo_files row whose blob_sha feeds the fingerprint.
    """
    conn.execute(
        "INSERT OR IGNORE INTO authors(email, canonical_name, is_primary) VALUES ('dan@x','Dan',1)"
    )
    conn.execute(
        "INSERT INTO projects(project_slug, display_name, status) VALUES (?,?,?)",
        (slug, "Project Alpha", "active"),
    )
    conn.execute(
        "INSERT INTO repos(repo_id, project_slug, primary_language, canonical_name, is_excluded) "
        "VALUES ('r_a', ?, 'Python', 'dan/alpha', 0)",
        (slug,),
    )
    conn.execute(
        "INSERT INTO repo_files(repo_id, path, blob_sha, lang, content, is_doc) "
        "VALUES ('r_a', 'README.md', 's_readme', 'Markdown', 'Alpha', 1)"
    )
    conn.commit()


# ---------------------------------------------------------------- migration idempotency


def test_migration_reapply_is_noop(tmp_path):
    conn = _db(tmp_path)
    # The deep-dive tables/index exist after the first apply.
    names = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('deep_dive_seeds','deep_dives','ix_deep_dives_slug_created')"
        )
    }
    assert names == {"deep_dive_seeds", "deep_dives", "ix_deep_dives_slug_created"}
    # Re-applying every migration is a no-op: nothing new, no error.
    newly = dbmod.apply_migrations(conn)
    assert newly == []


# ---------------------------------------------------------------- seed round-trip


def test_seed_round_trips_every_field(tmp_path):
    conn = _db(tmp_path)
    assert store.get_seed(conn, "pA") is None

    store.upsert_seed(
        conn, "pA",
        visibility="public",
        origin_note="Started as a weekend spike to replace a spreadsheet.",
        must_include="the migration off spreadsheets",
        must_avoid="internal client names",
        updated_utc="2026-07-12T00:00:00+00:00",
    )
    seed = store.get_seed(conn, "pA")
    assert seed == {
        "project_slug": "pA",
        "visibility": "public",
        "origin_note": "Started as a weekend spike to replace a spreadsheet.",
        "must_include": "the migration off spreadsheets",
        "must_avoid": "internal client names",
        "updated_utc": "2026-07-12T00:00:00+00:00",
    }

    # Upsert on the same slug replaces every field in place (still one row).
    store.upsert_seed(
        conn, "pA",
        visibility="private",
        origin_note="Rewritten framing.",
        must_include="the query core",
        must_avoid="revenue figures",
        updated_utc="2026-07-13T00:00:00+00:00",
    )
    seed = store.get_seed(conn, "pA")
    assert seed["visibility"] == "private"
    assert seed["origin_note"] == "Rewritten framing."
    assert seed["must_include"] == "the query core"
    assert seed["must_avoid"] == "revenue figures"
    assert seed["updated_utc"] == "2026-07-13T00:00:00+00:00"
    assert conn.execute("SELECT COUNT(*) FROM deep_dive_seeds").fetchone()[0] == 1


# ---------------------------------------------------------------- dive history


def test_two_dives_preserved_and_latest_is_newest(tmp_path):
    conn = _db(tmp_path)

    id1 = store.insert_dive(
        conn, "pA",
        created_utc="2026-07-12T01:00:00+00:00",
        kind="recon",
        params_json='{"window":"all"}',
        steer="focus on origin",
        prompt_version="v1",
        corpus_fingerprint="fp-old",
        markdown="# recon",
        mdx="<Recon/>",
        lint_json="[]",
        narrated=False,
    )
    id2 = store.insert_dive(
        conn, "pA",
        created_utc="2026-07-12T02:00:00+00:00",
        kind="revision",
        parent_id=id1,
        params_json='{"window":"all"}',
        steer="tighten the ending",
        prompt_version="v1",
        corpus_fingerprint="fp-new",
        markdown="# revision",
        narrated=True,
    )
    assert isinstance(id1, int) and isinstance(id2, int) and id1 != id2

    # Both dives are preserved (append-only), newest first in the history.
    history = store.list_dives(conn, "pA")
    assert [d["id"] for d in history] == [id2, id1]

    # latest_dive returns the newer row, and narrated is the stored int.
    latest = store.latest_dive(conn, "pA")
    assert latest["id"] == id2
    assert latest["kind"] == "revision"
    assert latest["parent_id"] == id1
    assert latest["narrated"] == 1

    # kinds filter (ticket 72): the latest row OF A GIVEN KIND, ignoring newer rows of other kinds.
    # id1 is a recon, id2 a revision, so the latest recon is id1 even though id2 is newer overall.
    assert store.latest_dive(conn, "pA", kinds=("recon",))["id"] == id1
    assert store.latest_dive(conn, "pA", kinds=("draft", "revision"))["id"] == id2
    assert store.latest_dive(conn, "pA", kinds=("draft",)) is None  # no draft row was inserted

    # get_dive fetches an arbitrary row by id, and the first dive kept narrated=0.
    first = store.get_dive(conn, id1)
    assert first["kind"] == "recon"
    assert first["parent_id"] is None
    assert first["narrated"] == 0

    # Unknown ids / empty history are None.
    assert store.get_dive(conn, 9999) is None
    assert store.latest_dive(conn, "no-such") is None
    assert store.list_dives(conn, "no-such") == []


# ---------------------------------------------------------------- staleness


def test_dive_is_stale_tracks_corpus_movement(tmp_path):
    conn = _db(tmp_path)
    _seed_corpus(conn, "pA")

    # A dive stamped with the CURRENT fingerprint is not stale.
    current_fp = profile.compute_fingerprint(conn, "pA")
    dive_id = store.insert_dive(
        conn, "pA",
        created_utc="2026-07-12T01:00:00+00:00",
        kind="draft",
        corpus_fingerprint=current_fp,
        markdown="# draft",
    )
    conn.commit()
    dive = store.get_dive(conn, dive_id)
    assert store.dive_is_stale(conn, dive) is False

    # Move the corpus: mutating a repo_files blob_sha changes the fingerprint.
    conn.execute("UPDATE repo_files SET blob_sha = 's_moved' WHERE repo_id='r_a' AND path='README.md'")
    conn.commit()
    assert profile.compute_fingerprint(conn, "pA") != current_fp
    assert store.dive_is_stale(conn, dive) is True

    # A dive with no stored fingerprint cannot be proven current -> stale.
    no_fp_id = store.insert_dive(conn, "pA", created_utc="2026-07-12T03:00:00+00:00", kind="recon")
    conn.commit()
    assert store.dive_is_stale(conn, store.get_dive(conn, no_fp_id)) is True
