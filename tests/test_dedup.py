"""1.4 - union-by-SHA + repo-identity (remote-first, local:<root> fallback, Loomwork guard)
and author crediting (only Dan; the collaborator + upstream-fork authors kept separate)."""

import subprocess
from pathlib import Path

from worklog import config as configmod
from worklog import db as dbmod
from worklog import harvest_git_ssh as gs
from worklog import identity
from worklog import seed as seedmod
from worklog import store

LOOM_ROOT = "e2bd729f696b"  # abbreviated shared root from Section 4.2 / worklog.toml
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if GIT_BASH.exists() else "bash"


def _db(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, configmod.load())
    return conn


# ----------------------------------------------------------------- repo identity

def test_remote_first_distinct_remotes_never_collapse_even_sharing_root():
    full_root = LOOM_ROOT + "0" * 28
    a = identity.repo_id_for("https://github.com/danrichardson/loomwork.git", full_root,
                             shared_roots=(LOOM_ROOT,))
    b = identity.repo_id_for("https://github.com/loomwork/marketing-site.git", full_root,
                             shared_roots=(LOOM_ROOT,))
    assert a == "github.com/danrichardson/loomwork"
    assert b == "github.com/loomwork/marketing-site"
    assert a != b  # distinct remotes stay distinct despite the shared root


def test_local_only_shared_root_disambiguated_by_name():
    full_root = LOOM_ROOT + "abc"
    a = identity.repo_id_for(None, full_root, rel_path="./sites/loomwork",
                             shared_roots=(LOOM_ROOT,))
    b = identity.repo_id_for(None, full_root, rel_path="./sites/othersite",
                             shared_roots=(LOOM_ROOT,))
    assert a == f"local:{full_root}:loomwork"
    assert b == f"local:{full_root}:othersite"
    assert a != b  # would WRONGLY collapse without the guard


def test_same_local_repo_across_machines_still_collapses():
    full_root = LOOM_ROOT + "abc"
    # same repo, different machine src roots -> same repo_id (basename is machine-independent)
    win = identity.repo_id_for(None, full_root, rel_path="/c/Users/winadmin/src/loomwork",
                               shared_roots=(LOOM_ROOT,))
    mac = identity.repo_id_for(None, full_root, rel_path="/Users/devuser/src/loomwork",
                               shared_roots=(LOOM_ROOT,))
    assert win == mac


def test_non_shared_root_local_repo_not_disambiguated():
    assert identity.repo_id_for(None, "abc123def", rel_path="./x/foo",
                                shared_roots=(LOOM_ROOT,)) == "local:abc123def"


def test_local_fallback_only_when_no_remote():
    assert identity.repo_id_for("https://github.com/x/y.git", "root1") == "github.com/x/y"
    assert identity.repo_id_for(None, "root1") == "local:root1"
    assert identity.repo_id_for(None, None) is None


# --------------------------------------------------------------------- union by SHA

def test_same_sha_under_two_repos_stays_one_row(tmp_path):
    conn = _db(tmp_path)
    conn.execute("INSERT INTO repos(repo_id) VALUES ('repoA'),('repoB')")
    conn.execute("INSERT OR IGNORE INTO commits(sha, repo_id) VALUES ('X','repoA')")
    conn.execute("INSERT OR IGNORE INTO commits(sha, repo_id) VALUES ('X','repoB')")
    assert conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == 1
    # the first writer wins the repo_id; a machine is provenance, not a multiplier
    assert conn.execute("SELECT repo_id FROM commits WHERE sha='X'").fetchone()[0] == "repoA"


# ------------------------------------------------------------- author classification

def test_classify_author():
    cfg = configmod.load()["authors"]
    kw = dict(primary_emails=cfg["primary_emails"],
              collaborator_emails=cfg["collaborator_emails"],
              exclude_authors=cfg["exclude_authors"])
    assert identity.classify_author("dan@freepdx.com", "Dan Richardson", **kw) == "primary"
    assert identity.classify_author("DAN@THROUGHLINETECH.NET", "Dan", **kw) == "primary"
    assert identity.classify_author("collaborator@example.com", "Alex Collaborator", **kw) == "collaborator"
    assert identity.classify_author("x@y.com", "SigNoz", **kw) == "excluded"
    assert identity.classify_author("ytdl@example.com", "yt", **kw) == "excluded"
    assert identity.classify_author("someone@else.com", "Someone", **kw) == "other"


def test_seeded_shared_root_is_available_to_store(tmp_path):
    conn = _db(tmp_path)
    meta = store.repo_meta(conn)
    assert LOOM_ROOT in "".join(meta["shared_roots"])


# ---------------------------------------------- real-git integration of the Loomwork case

def _git(args, cwd, env=None):
    import os
    e = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(cwd), "PATH": os.environ.get("PATH", ""),
         "GIT_AUTHOR_NAME": "Dan", "GIT_AUTHOR_EMAIL": "dan@freepdx.com",
         "GIT_COMMITTER_NAME": "Dan", "GIT_COMMITTER_EMAIL": "dan@freepdx.com"}
    if env:
        e.update(env)
    return subprocess.run(["git", *args], cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, check=True).stdout.strip()


def test_two_local_repos_sharing_a_real_root_do_not_collapse(tmp_path):
    """Build two repos that genuinely SHARE a root commit (repo2 = clone of repo1), strip
    their remotes so they're local-only, and prove the guard keeps them as two repo rows."""
    conn = _db(tmp_path)
    src = tmp_path / "src"; src.mkdir()
    date = "2026-02-10T12:00:00-08:00"
    env = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    r1 = src / "loomwork"; r1.mkdir()
    _git(["init", "-q", "-b", "main"], r1)
    (r1 / "f.txt").write_text("root\n")
    _git(["add", "-A"], r1); _git(["commit", "-qm", "shared root"], r1, env)
    root = _git(["rev-list", "--max-parents=0", "HEAD"], r1)
    # repo2 shares the exact root commit
    _git(["clone", "-q", str(r1), str(src / "marketingsite")], src)
    r2 = src / "marketingsite"
    _git(["remote", "remove", "origin"], r2)  # make both local-only
    (r2 / "g.txt").write_text("fork change\n")
    _git(["add", "-A"], r2); _git(["commit", "-qm", "fork commit"], r2, env)

    # point the shared-root guard at the actual root, then harvest the tree over "ssh"
    conn.execute("UPDATE config SET value=? WHERE key='shared_root_collision'", (root,))
    conn.commit()

    def runner(target, key, remote_cmd, stdin_data, **kw):
        p = subprocess.run([BASH, str(gs.SCAN_SH), str(src), "2026-01-01"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        return p.returncode, p.stdout, p.stderr

    m = {"name": "dev-windows", "ssh_target": "x", "src_root": str(src), "role": "dev"}
    gs.harvest_machine(conn, m, key=None, runner=runner)

    repo_ids = {r[0] for r in conn.execute("SELECT repo_id FROM repos")}
    # two DISTINCT rows, both disambiguated by name - NOT one collapsed row
    assert repo_ids == {f"local:{root}:loomwork", f"local:{root}:marketingsite"}
