"""4.4 - worklog/auth.py: password hashing + server-side session unit tests.

Pure db-in/db-out logic, no FastAPI/HTTP involved (see auth.py's module docstring) - the HTTP-
level behavior (the login gate, cookie flags, the /docs decision, etc.) is covered separately in
tests/test_web.py. Uses a bare migrated db (worklog/db.py's apply_migrations), not the query-core
fixture in test_web.py, since these tests never touch commits/repos/etc.
"""

from datetime import timedelta

from worklog import auth
from worklog import db as dbmod


def _db(tmp_path, name="auth.db"):
    conn = dbmod.connect(tmp_path / name)
    dbmod.apply_migrations(conn)
    return conn


# ------------------------------------------------------------------------------ password hashing


def test_hash_password_roundtrips_via_verify():
    stored = auth.hash_password("correct horse battery staple")
    assert auth.verify_password("correct horse battery staple", stored)


def test_hash_password_wrong_password_fails():
    stored = auth.hash_password("correct horse battery staple")
    assert not auth.verify_password("wrong password", stored)


def test_hash_password_is_self_describing_and_not_plaintext():
    stored = auth.hash_password("w0rkl0gpassw0rd")
    parts = stored.split("$")
    assert len(parts) == 4
    algo, iterations, salt_hex, hash_hex = parts
    assert algo == "pbkdf2_sha256"
    assert int(iterations) > 0
    bytes.fromhex(salt_hex)  # does not raise
    bytes.fromhex(hash_hex)  # does not raise
    assert "w0rkl0gpassw0rd" not in stored


def test_hash_password_uses_a_fresh_random_salt_each_call():
    """Two hashes of the SAME password must differ (random per-hash salt, not one fixed
    per-install salt) - otherwise identical passwords would produce identical stored hashes,
    leaking equality across (hypothetical future) multiple accounts/rows."""
    a = auth.hash_password("w0rkl0gpassw0rd")
    b = auth.hash_password("w0rkl0gpassw0rd")
    assert a != b
    assert auth.verify_password("w0rkl0gpassw0rd", a)
    assert auth.verify_password("w0rkl0gpassw0rd", b)


def test_verify_password_rejects_malformed_stored_value_without_raising():
    assert not auth.verify_password("anything", "not-a-valid-stored-hash")
    assert not auth.verify_password("anything", "")
    assert not auth.verify_password("anything", "pbkdf2_sha256$oops$too$few$fields$here")


def test_verify_password_rejects_unknown_algorithm():
    stored = auth.hash_password("w0rkl0gpassw0rd")
    forged = stored.replace("pbkdf2_sha256", "md5", 1)
    assert not auth.verify_password("w0rkl0gpassw0rd", forged)


# --------------------------------------------------------------------------- admin_credential


def test_ensure_default_admin_seeds_once(tmp_path):
    conn = _db(tmp_path)
    assert auth.get_password_hash(conn) is None

    auth.ensure_default_admin(conn)
    first = auth.get_password_hash(conn)
    assert first is not None
    assert auth.verify_password(auth.DEFAULT_PASSWORD, first)

    # idempotent: calling again does not re-seed / change the stored hash
    auth.ensure_default_admin(conn)
    assert auth.get_password_hash(conn) == first


def test_set_password_hash_overwrites_the_single_row(tmp_path):
    conn = _db(tmp_path)
    auth.ensure_default_admin(conn)
    new_hash = auth.hash_password("a brand new password")

    auth.set_password_hash(conn, new_hash)

    assert auth.get_password_hash(conn) == new_hash
    row_count = conn.execute("SELECT COUNT(*) FROM admin_credential").fetchone()[0]
    assert row_count == 1  # still exactly one row, not a second inserted


# --------------------------------------------------------------------------------- sessions


def test_create_and_validate_session(tmp_path):
    conn = _db(tmp_path)
    token = auth.create_session(conn)
    assert isinstance(token, str) and len(token) > 20
    assert auth.validate_session(conn, token)


def test_validate_session_false_for_unknown_token(tmp_path):
    conn = _db(tmp_path)
    assert not auth.validate_session(conn, "never-issued")


def test_validate_session_false_for_none(tmp_path):
    conn = _db(tmp_path)
    assert not auth.validate_session(conn, None)


def test_expired_session_is_invalid_and_lazily_deleted(tmp_path):
    conn = _db(tmp_path)
    token = auth.create_session(conn, ttl=timedelta(seconds=-1))  # already expired

    assert not auth.validate_session(conn, token)
    row = conn.execute("SELECT 1 FROM sessions WHERE token = ?", (token,)).fetchone()
    assert row is None  # lazily cleaned up by validate_session


def test_delete_session_is_a_noop_on_unknown_or_none_token(tmp_path):
    conn = _db(tmp_path)
    auth.delete_session(conn, None)  # must not raise
    auth.delete_session(conn, "never-issued")  # must not raise


def test_delete_session_invalidates_it(tmp_path):
    conn = _db(tmp_path)
    token = auth.create_session(conn)
    assert auth.validate_session(conn, token)

    auth.delete_session(conn, token)

    assert not auth.validate_session(conn, token)


def test_delete_other_sessions_keeps_the_given_token(tmp_path):
    conn = _db(tmp_path)
    keep = auth.create_session(conn)
    drop_a = auth.create_session(conn)
    drop_b = auth.create_session(conn)

    auth.delete_other_sessions(conn, keep_token=keep)

    assert auth.validate_session(conn, keep)
    assert not auth.validate_session(conn, drop_a)
    assert not auth.validate_session(conn, drop_b)


def test_delete_other_sessions_with_no_keep_token_drops_everything(tmp_path):
    conn = _db(tmp_path)
    a = auth.create_session(conn)
    b = auth.create_session(conn)

    auth.delete_other_sessions(conn, keep_token=None)

    assert not auth.validate_session(conn, a)
    assert not auth.validate_session(conn, b)


# ---------------------------------------------------------------------- login rate limiting


def test_is_login_locked_out_false_with_no_recorded_failures():
    auth.reset_login_attempts()
    assert not auth.is_login_locked_out("1.2.3.4")


def test_lockout_triggers_at_the_limit_not_before():
    auth.reset_login_attempts()
    for _ in range(auth.LOGIN_ATTEMPT_LIMIT - 1):
        auth.record_login_failure("1.2.3.4")
    assert not auth.is_login_locked_out("1.2.3.4")

    auth.record_login_failure("1.2.3.4")
    assert auth.is_login_locked_out("1.2.3.4")


def test_lockout_is_scoped_per_client_key():
    auth.reset_login_attempts()
    for _ in range(auth.LOGIN_ATTEMPT_LIMIT):
        auth.record_login_failure("1.2.3.4")

    assert auth.is_login_locked_out("1.2.3.4")
    assert not auth.is_login_locked_out("5.6.7.8")  # a different caller is unaffected


def test_clear_login_failures_lifts_the_lockout():
    auth.reset_login_attempts()
    for _ in range(auth.LOGIN_ATTEMPT_LIMIT):
        auth.record_login_failure("1.2.3.4")
    assert auth.is_login_locked_out("1.2.3.4")

    auth.clear_login_failures("1.2.3.4")

    assert not auth.is_login_locked_out("1.2.3.4")


def test_old_failures_age_out_of_the_window():
    """A failure recorded outside LOGIN_ATTEMPT_WINDOW must not count toward the limit."""
    auth.reset_login_attempts()
    from datetime import timedelta

    stale = auth._utc_now() - auth.LOGIN_ATTEMPT_WINDOW - timedelta(seconds=1)
    auth._login_failures["1.2.3.4"] = [stale] * auth.LOGIN_ATTEMPT_LIMIT

    assert not auth.is_login_locked_out("1.2.3.4")
