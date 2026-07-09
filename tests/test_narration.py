"""Phase 5 / ticket 25 (5.2): optional narration via the Anthropic-shaped api-router.

Covers worklog/narration.py (URL/model resolution, Anthropic-shaped request body, text
extraction, graceful degradation) with an injected `fetch` so no network is touched, plus the
CLI `--narrate` wiring in worklog/cli.py (off by default; stdout in table mode, stderr in JSON
mode; "unavailable" note when the api-router returns None). The web POST /api/narrate route is
covered in tests/test_web.py alongside the other route tests.
"""

import urllib.error

from worklog import cli
from worklog import db as dbmod
from worklog import narration
from worklog import query


def _write_env(tmp_path, text):
    p = tmp_path / ".env"
    p.write_text(text, encoding="utf-8")
    return p


def _messages_reply(text):
    """A minimal Anthropic Messages-API response envelope."""
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


# ------------------------------------------------------------------- narration core


def test_narrate_no_url_returns_none(tmp_path):
    env = _write_env(tmp_path, "LOCAL_TZ=America/Los_Angeles\n")  # no APIROUTER_URL
    assert narration.narrate({"projects": 3}, env_path=env) is None


def test_narrate_builds_anthropic_body_and_returns_text():
    captured = {}

    def fake_fetch(url, body, timeout):
        captured["url"] = url
        captured["body"] = body
        captured["timeout"] = timeout
        return _messages_reply("You worked mostly on pA.")

    out = narration.narrate(
        [{"project_slug": "pA", "commits": 5}],
        apirouter_url="http://router.local/v1/messages",
        model="claude-opus-4-8",
        fetch=fake_fetch,
    )
    assert out == "You worked mostly on pA."
    assert captured["url"] == "http://router.local/v1/messages"
    body = captured["body"]
    assert body["model"] == "claude-opus-4-8"
    assert isinstance(body["max_tokens"], int) and body["max_tokens"] > 0
    assert body["system"]  # a system prompt is sent
    assert body["messages"][0]["role"] == "user"
    # the serialized result is embedded in the user message
    assert "pA" in body["messages"][0]["content"]
    # no sampling params (removed on current Claude models) - minimal, compatible body
    assert "temperature" not in body and "top_p" not in body


def test_narrate_reads_url_and_model_from_env(tmp_path):
    env = _write_env(
        tmp_path,
        "APIROUTER_URL=http://hub-router/v1/messages\nAPIROUTER_MODEL=claude-haiku-4-5\n",
    )
    captured = {}

    def fake_fetch(url, body, timeout):
        captured["url"] = url
        captured["model"] = body["model"]
        return _messages_reply("ok")

    out = narration.narrate({"x": 1}, env_path=env, fetch=fake_fetch)
    assert out == "ok"
    assert captured["url"] == "http://hub-router/v1/messages"
    assert captured["model"] == "claude-haiku-4-5"


def test_narrate_defaults_model_when_env_lacks_it(tmp_path):
    env = _write_env(tmp_path, "APIROUTER_URL=http://hub-router/v1/messages\n")
    captured = {}

    def fake_fetch(url, body, timeout):
        captured["model"] = body["model"]
        return _messages_reply("ok")

    narration.narrate({"x": 1}, env_path=env, fetch=fake_fetch)
    assert captured["model"] == narration.DEFAULT_MODEL


def test_narrate_fetch_error_returns_none():
    def boom(url, body, timeout):
        raise urllib.error.URLError("connection refused")

    assert narration.narrate({"x": 1}, apirouter_url="http://x", fetch=boom) is None


def test_narrate_malformed_response_returns_none():
    def bad(url, body, timeout):
        return {"error": {"message": "nope"}}  # no content list

    assert narration.narrate({"x": 1}, apirouter_url="http://x", fetch=bad) is None


def test_narrate_empty_text_returns_none():
    def empty(url, body, timeout):
        return {"content": [{"type": "text", "text": "   "}]}

    assert narration.narrate({"x": 1}, apirouter_url="http://x", fetch=empty) is None


def test_query_narrate_delegates():
    # query.narrate is the Section 7 entry point; it must forward kwargs to worklog.narration.
    def fake_fetch(url, body, timeout):
        return _messages_reply("delegated")

    assert query.narrate({"x": 1}, apirouter_url="http://x", fetch=fake_fetch) == "delegated"


# ------------------------------------------------------------------- CLI --narrate


def _empty_db(tmp_path):
    conn = dbmod.connect(tmp_path / "n.db")
    dbmod.apply_migrations(conn)
    conn.close()
    return tmp_path / "n.db"


def _db_with_one_commit(tmp_path):
    db = _empty_db(tmp_path)
    conn = dbmod.connect(db)
    conn.executescript(
        """
        INSERT INTO authors(email, canonical_name, is_primary) VALUES ('dan@x','Dan',1);
        INSERT INTO repos(repo_id, project_slug, family, is_excluded) VALUES ('r1','pA','fam',0);
        """
    )
    conn.execute(
        "INSERT INTO commits(sha, repo_id, author_email, authored_date_local, authored_utc, "
        "subject, is_merge, insertions, deletions) "
        "VALUES ('s1','r1','dan@x','2026-02-02','2026-02-02T12:00:00+00:00','hi',0,1,0)"
    )
    conn.commit()
    conn.close()
    return db


def test_cli_no_narrate_flag_never_calls_narrate(tmp_path, monkeypatch, capsys):
    db = _empty_db(tmp_path)

    def explode(*a, **k):
        raise AssertionError("narrate must not be called without --narrate")

    monkeypatch.setattr(query, "narrate", explode)
    rc = cli.main(["--db", str(db), "recent", "--json"])
    assert rc == 0
    out = capsys.readouterr()
    assert out.out.strip() == "[]"  # pure JSON, no narration


def test_cli_narrate_json_goes_to_stderr(tmp_path, monkeypatch, capsys):
    db = _empty_db(tmp_path)
    monkeypatch.setattr(query, "narrate", lambda result, **k: "SUMMARY-TEXT")
    rc = cli.main(["--db", str(db), "recent", "--json", "--narrate"])
    assert rc == 0
    out = capsys.readouterr()
    assert out.out.strip() == "[]"  # stdout stays valid JSON
    assert "SUMMARY-TEXT" in out.err  # narration on stderr


def test_cli_narrate_table_goes_to_stdout(tmp_path, monkeypatch, capsys):
    db = _db_with_one_commit(tmp_path)
    monkeypatch.setattr(query, "narrate", lambda result, **k: "SUMMARY-TEXT")
    rc = cli.main(["--db", str(db), "recent", "--narrate"])
    assert rc == 0
    out = capsys.readouterr()
    assert "narration:" in out.out
    assert "SUMMARY-TEXT" in out.out


def test_cli_narrate_unavailable_notes_on_stderr(tmp_path, monkeypatch, capsys):
    db = _empty_db(tmp_path)
    monkeypatch.setattr(query, "narrate", lambda result, **k: None)
    rc = cli.main(["--db", str(db), "recent", "--json", "--narrate"])
    assert rc == 0
    out = capsys.readouterr()
    assert "narration unavailable" in out.err
