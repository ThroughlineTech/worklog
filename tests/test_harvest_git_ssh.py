"""1.3 - git_ssh harvester: scan.sh (run for real), parse, local-only capture, provenance,
offline-skip. The SSH transport is injected; scan.sh itself runs against real git repos."""

import subprocess
from pathlib import Path

from worklog import config as configmod
from worklog import db as dbmod
from worklog import harvest_git_ssh as gs
from worklog import harvest_git_mirror as gm
from worklog import seed as seedmod

DAN = ("dan@freepdx.com", "Dan Richardson")
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if GIT_BASH.exists() else "bash"


def _db(tmp_path):
    conn = dbmod.connect(tmp_path / "w.db")
    dbmod.apply_migrations(conn)
    seedmod.seed(conn, configmod.load())
    return conn


def _git(args, cwd, env=None):
    e = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(cwd),
         "GIT_AUTHOR_NAME": "Dan", "GIT_AUTHOR_EMAIL": "dan@freepdx.com",
         "GIT_COMMITTER_NAME": "Dan", "GIT_COMMITTER_EMAIL": "dan@freepdx.com"}
    import os
    e["PATH"] = os.environ.get("PATH", "")
    if env:
        e.update(env)
    subprocess.run(["git", *args], cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, check=True)


def _make_src_tree(root: Path):
    """A src root with a remote-having repo and a local-only excluded repo."""
    root.mkdir(parents=True)
    date = "2026-02-10T12:00:00-08:00"
    env = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    # remote-having repo
    a = root / "repoA"; a.mkdir()
    _git(["init", "-q", "-b", "main"], a)
    _git(["remote", "add", "origin", "https://github.com/danrichardson/repoa.git"], a)
    (a / "a.txt").write_text("hi\n")
    _git(["add", "-A"], a); _git(["commit", "-qm", "repoA one"], a, env)
    # local-only repo whose name is on the exclusion list
    b = root / "survey-smoketest7"; b.mkdir()
    _git(["init", "-q", "-b", "main"], b)
    (b / "b.txt").write_text("yo\n")
    _git(["add", "-A"], b); _git(["commit", "-qm", "local only"], b, env)
    return root


def _local_runner(src_root, since="2026-01-01"):
    """A runner that runs scan.sh for real against src_root (stands in for the SSH transport)."""
    def runner(target, key, remote_cmd, stdin_data, **kw):
        proc = subprocess.run(
            [BASH, str(gs.SCAN_SH), str(src_root), since],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace")
        return proc.returncode, proc.stdout, proc.stderr
    return runner


def test_parse_scan_roundtrip():
    rec = gs.US.join(["repoA", "https://x/y.git", "root1", "sha1",
                      "dan@freepdx.com", "Dan", "2026-02-01T00:00:00-08:00",
                      "2026-02-01T00:00:00-08:00", "subject one"])
    out = gs.RS + rec + gs.RS + gs.US.join(
        ["loc", "", "root2", "sha2", "dan@freepdx.com", "Dan",
         "2026-03-01T00:00:00-08:00", "2026-03-01T00:00:00-08:00", "subj two"]) + "\n"
    recs = gs.parse_scan(out)
    assert [r["sha"] for r in recs] == ["sha1", "sha2"]
    assert recs[1]["remote"] == "" and recs[1]["relpath"] == "loc"


def test_local_only_capture_and_exclusion(tmp_path):
    conn = _db(tmp_path)
    src = _make_src_tree(tmp_path / "src")
    machine = {"name": "dev-windows", "ssh_target": "x", "src_root": str(src), "role": "dev"}
    res = gs.harvest_machine(conn, machine, key=None, runner=_local_runner(src),
                             now_utc="2026-07-08T00:00:00+00:00")
    assert res["contacted"] and res["added"] == 2

    # remote repo keyed by remote; local-only repo keyed by local:<root>
    repos = {r["canonical_name"]: r for r in conn.execute(
        "SELECT canonical_name, repo_id, is_excluded FROM repos")}
    assert repos["repoa"]["repo_id"] == "github.com/danrichardson/repoa"
    assert repos["survey-smoketest7"]["repo_id"].startswith("local:")
    # excluded local-only repo contributes 0 Dan commits; the other repo's commit counts
    assert repos["survey-smoketest7"]["is_excluded"] == 1
    assert conn.execute("SELECT COUNT(*) FROM v_dan_commits").fetchone()[0] == 1

    # provenance recorded for every sha seen on this machine
    machs = {r[0] for r in conn.execute("SELECT machine FROM commit_machines")}
    assert machs == {"dev-windows"}
    assert conn.execute("SELECT COUNT(*) FROM commit_machines").fetchone()[0] == 2
    # online_last_utc stamped on successful contact
    assert conn.execute(
        "SELECT online_last_utc FROM machines WHERE name='dev-windows'").fetchone()[0] \
        == "2026-07-08T00:00:00+00:00"


def test_offline_machine_is_skipped_not_hung(tmp_path):
    conn = _db(tmp_path)

    def dead_runner(target, key, remote_cmd, stdin_data, **kw):
        return 255, "", "ssh: connect to host x port 22: Connection timed out"

    machine = {"name": "dev-windows-2", "ssh_target": "x", "src_root": "/c/Users/x/src",
               "role": "dev"}
    res = gs.harvest_machine(conn, machine, key=None, runner=dead_runner,
                             scan_text="#!/bin/sh\n")
    assert res["contacted"] is False and res["added"] == 0
    # machine row NOT stamped online when the contact failed
    assert conn.execute(
        "SELECT online_last_utc FROM machines WHERE name='dev-windows-2'").fetchone()[0] is None


def test_provenance_across_two_machines_no_double_count(tmp_path):
    conn = _db(tmp_path)
    src = _make_src_tree(tmp_path / "src")
    for name in ("dev-windows", "dev-mac"):
        m = {"name": name, "ssh_target": "x", "src_root": str(src), "role": "dev"}
        gs.harvest_machine(conn, m, key=None, runner=_local_runner(src),
                           now_utc="2026-07-08T00:00:00+00:00")
    # union by SHA: 2 commit rows, but provenance on BOTH machines (4 commit_machines rows)
    assert conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM commit_machines").fetchone()[0] == 4
    sha = conn.execute("SELECT sha FROM commits LIMIT 1").fetchone()[0]
    seen_on = {r[0] for r in conn.execute(
        "SELECT machine FROM commit_machines WHERE sha=?", (sha,))}
    assert seen_on == {"dev-windows", "dev-mac"}


def test_ssh_supplements_mirror_without_double_counting(tmp_path, repo_builder):
    """A sha already harvested from the mirror is not re-inserted by ssh, but ssh still
    records this machine's provenance for it."""
    conn = _db(tmp_path)
    # build a repo, mirror it, harvest via git_mirror
    repo_builder.commit("a.txt", "one\n", *DAN, "2026-02-10T12:00:00-08:00", "shared commit")
    mirror = repo_builder.mirror(tmp_path / "m.git")
    remote = "https://github.com/danrichardson/repoa.git"
    with conn:
        gm.harvest_mirror(conn, mirror, remote, since="2026-01-01")
    n_after_mirror = conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0]

    # the same repo present in a src tree with the SAME origin remote
    src = tmp_path / "src"; (src / "repoA").mkdir(parents=True)
    _git(["clone", "-q", str(repo_builder.src), str(src / "repoA")], src)
    _git(["remote", "set-url", "origin", remote], src / "repoA")
    m = {"name": "dev-windows", "ssh_target": "x", "src_root": str(src), "role": "dev"}
    res = gs.harvest_machine(conn, m, key=None, runner=_local_runner(src))
    assert res["added"] == 0  # nothing new; mirror already had it
    assert conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0] == n_after_mirror
    # but provenance for dev-windows is now recorded
    assert conn.execute("SELECT COUNT(*) FROM commit_machines WHERE machine='dev-windows'"
                        ).fetchone()[0] >= 1


def test_remote_cmd_uses_full_bash_path_for_windows_machine():
    m = {"name": "dev-windows", "ssh_target": "x", "src_root": "/c/Users/winadmin/src",
         "remote_bash": "C:/Program Files/Git/bin/bash.exe"}
    cmd = gs._remote_cmd(m, "/c/Users/winadmin/src", "2026-01-01")
    assert cmd.startswith('"C:/Program Files/Git/bin/bash.exe" -s -- ')
    # default machine just uses bash
    assert gs._remote_cmd({"name": "mac"}, "/x", "2026-01-01").startswith("bash -s -- ")


def test_build_ssh_argv_enforces_batchmode_and_timeout():
    argv = gs.build_ssh_argv("devuser@host", "/root/.ssh/k", "bash -s")
    assert "BatchMode=yes" in argv
    assert "ConnectTimeout=15" in argv
    assert argv[argv.index("-i") + 1] == "/root/.ssh/k"
