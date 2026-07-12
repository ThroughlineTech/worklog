"""1.3 - git_ssh harvester: scan.sh (run for real), parse, local-only capture, provenance,
offline-skip. The SSH transport is injected; scan.sh itself runs against real git repos.
Ticket 43 adds the local-only repo_files file-fetch (injected runner, no live network)."""

import base64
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


# --------------------------------------------------------- 43: local-only file-fetch
#
# The SSH file-fetch for local-only repos (repo_id local:<root>, no hub bare mirror):
# ls-tree listing parsed with the SAME parse_ls_tree/classify_file as the mirror snapshot,
# ONE cat-file --batch round trip for the changed blobs (base64-wrapped for the text-mode
# transport), rows written through the SHARED store.upsert_repo_file. All through the
# injected runner - no live network.

SHA_README = "1" * 40
SHA_APP = "2" * 40
SHA_APP2 = "3" * 40
SHA_DEP = "4" * 40
SHA_BIG = "5" * 40
SHA_PNG = "6" * 40
SHA_NUL = "7" * 40
SHA_BAD = "8" * 40
SHA_GONE = "9" * 40


def _lstree(*entries):
    """ls-tree -r -l -z shaped listing: 'mode blob sha size\\tpath' NUL-terminated."""
    return "".join(f"100644 blob {sha} {size:>7}\t{path}\x00" for sha, size, path in entries)


def _batch_bytes(pairs):
    """cat-file --batch shaped stream for [(sha, raw_bytes)]; raw None -> 'missing'."""
    out = b""
    for sha, raw in pairs:
        if raw is None:
            out += f"{sha} missing\n".encode()
        else:
            out += f"{sha} blob {len(raw)}\n".encode() + raw + b"\n"
    return out


def _heredoc_start(lines):
    """Index of the first sha line in a cat-batch script (right after the git line)."""
    return next(i for i, l in enumerate(lines) if "cat-file --batch" in l) + 1


def _fetch_runner(listing, blob_map, calls=None, scan_out=""):
    """A fake runner dispatching on the stdin script like the real remote would: the
    ls-tree script returns the listing, the cat-file script returns base64 of ONLY the
    blobs its heredoc requested, anything else is the scan.sh pass."""
    def runner(target, key, remote_cmd, stdin_data, **kw):
        if calls is not None:
            calls.append((remote_cmd, stdin_data))
        if "ls-tree" in stdin_data:
            return 0, listing, ""
        if "cat-file --batch" in stdin_data:
            lines = stdin_data.splitlines()
            shas = lines[_heredoc_start(lines):lines.index("WORKLOG_SHAS")]
            data = _batch_bytes([(s, blob_map.get(s)) for s in shas])
            return 0, base64.b64encode(data).decode("ascii") + "\n", ""
        return 0, scan_out, ""
    return runner


def test_parse_cat_file_batch_length_delimited():
    # content is length-delimited: newlines and even the heredoc marker inside a blob are
    # data, and a 'missing' record carries no payload and does not derail later records
    readme = b"# Title\n\nWORKLOG_SHAS is content here, not a delimiter\n"
    app = b"print('hi')\n"
    data = _batch_bytes([(SHA_README, readme), (SHA_GONE, None), (SHA_APP, app)])
    assert gs.parse_cat_file_batch(data) == {SHA_README: readme, SHA_APP: app}


def test_cat_batch_script_embeds_deduped_shas_in_heredoc():
    script = gs._cat_batch_script([SHA_APP, SHA_README, SHA_APP])
    lines = script.splitlines()
    assert lines[0] == "set -o pipefail"  # a mid-stream git death must not exit 0 via base64
    assert lines[1] == "git -C \"$1\" cat-file --batch <<'WORKLOG_SHAS' | base64"
    assert lines[2:lines.index("WORKLOG_SHAS")] == [SHA_APP, SHA_README]  # deduped, ordered


def test_fetch_repo_files_stores_classified_files(tmp_path):
    conn = _db(tmp_path)
    listing = _lstree(
        (SHA_README, 8, "README.md"),
        (SHA_APP, 12, "src/app.py"),
        (SHA_DEP, 10, "node_modules/dep/index.js"),   # junk dir -> excluded
        (SHA_BIG, gm.SIZE_CAP + 1, "big.py"),          # over the size cap -> excluded
        (SHA_PNG, 10, "logo.png"),                     # binary extension -> excluded
    )
    blob_map = {SHA_README: b"# Title\n", SHA_APP: b"print('hi')\n"}
    calls = []
    machine = {"name": "dev-windows", "ssh_target": "x"}
    st = gs.fetch_repo_files(conn, machine, None, "local:roottool",
                             "/c/Users/winadmin/src/toolbox",
                             runner=_fetch_runner(listing, blob_map, calls),
                             run_utc="2026-07-12T00:00:00+00:00")
    assert st["covered"] is True
    assert st["files_stored"] == 2 and st["files_unchanged"] == 0

    rows = {r["path"]: r for r in conn.execute(
        "SELECT path, blob_sha, size, lang, content, is_doc, updated_utc FROM repo_files")}
    # EXACTLY the doc + source file stored, with the same columns the mirror path writes
    assert set(rows) == {"README.md", "src/app.py"}
    assert rows["README.md"]["is_doc"] == 1 and rows["README.md"]["lang"] == "Markdown"
    assert rows["README.md"]["content"] == "# Title\n"
    assert rows["src/app.py"]["is_doc"] == 0 and rows["src/app.py"]["lang"] == "Python"
    assert rows["src/app.py"]["blob_sha"] == SHA_APP and rows["src/app.py"]["size"] == 12
    assert rows["src/app.py"]["updated_utc"] == "2026-07-12T00:00:00+00:00"

    # ONE cat-file round trip, fed ONLY the included+changed shas (junk never requested)
    cat = [s for _, s in calls if "cat-file --batch" in s]
    assert len(cat) == 1
    lines = cat[0].splitlines()
    assert set(lines[_heredoc_start(lines):lines.index("WORKLOG_SHAS")]) == {SHA_README, SHA_APP}
    # both round trips ran `<bash> -s -- "<repo path>"` (script on stdin, path as $1)
    assert all(cmd == 'bash -s -- "/c/Users/winadmin/src/toolbox"' for cmd, _ in calls)


def test_fetch_repo_files_incremental_unchanged_not_refetched(tmp_path):
    conn = _db(tmp_path)
    listing = _lstree((SHA_README, 8, "README.md"), (SHA_APP, 12, "src/app.py"))
    blob_map = {SHA_README: b"# Title\n", SHA_APP: b"print('hi')\n"}
    machine = {"name": "dev-windows", "ssh_target": "x"}
    first = gs.fetch_repo_files(conn, machine, None, "local:r1", "/src/toolbox",
                                runner=_fetch_runner(listing, blob_map),
                                run_utc="2026-06-01T00:00:00+00:00")
    assert first["files_stored"] == 2
    before = {r["path"]: (r["blob_sha"], r["updated_utc"]) for r in
              conn.execute("SELECT path, blob_sha, updated_utc FROM repo_files")}

    # identical second run: everything unchanged, NO cat-file round trip, rows untouched
    calls = []
    second = gs.fetch_repo_files(conn, machine, None, "local:r1", "/src/toolbox",
                                 runner=_fetch_runner(listing, blob_map, calls),
                                 run_utc="2099-01-01T00:00:00+00:00")
    assert second["files_stored"] == 0 and second["files_unchanged"] == 2
    assert not any("cat-file" in s for _, s in calls)  # skipped the fetch round trip
    after = {r["path"]: (r["blob_sha"], r["updated_utc"]) for r in
             conn.execute("SELECT path, blob_sha, updated_utc FROM repo_files")}
    assert after == before  # rows untouched INCLUDING updated_utc (no rewrite of unchanged)

    # one blob changes: only that file is re-fetched and rewritten
    listing2 = _lstree((SHA_README, 8, "README.md"), (SHA_APP2, 9, "src/app.py"))
    calls2 = []
    third = gs.fetch_repo_files(conn, machine, None, "local:r1", "/src/toolbox",
                                runner=_fetch_runner(listing2, {SHA_APP2: b"print(2)\n"}, calls2),
                                run_utc="2099-02-02T00:00:00+00:00")
    assert third["files_stored"] == 1 and third["files_unchanged"] == 1
    cat = [s for _, s in calls2 if "cat-file" in s]
    lines = cat[0].splitlines()
    assert lines[_heredoc_start(lines):lines.index("WORKLOG_SHAS")] == [SHA_APP2]  # README not re-requested
    app = conn.execute("SELECT blob_sha, content, updated_utc FROM repo_files "
                       "WHERE path='src/app.py'").fetchone()
    assert app["blob_sha"] == SHA_APP2 and app["content"] == "print(2)\n"
    assert app["updated_utc"] == "2099-02-02T00:00:00+00:00"
    assert conn.execute("SELECT updated_utc FROM repo_files WHERE path='README.md'"
                        ).fetchone()[0] == "2026-06-01T00:00:00+00:00"


def test_fetch_repo_files_skips_binary_missing_and_bad_utf8(tmp_path):
    conn = _db(tmp_path)
    listing = _lstree((SHA_NUL, 4, "a.py"), (SHA_BAD, 4, "b.py"), (SHA_GONE, 4, "c.py"))
    blob_map = {SHA_NUL: b"a\x00b\n", SHA_BAD: b"\xff\xfe!\n"}  # SHA_GONE -> missing
    st = gs.fetch_repo_files(conn, {"name": "m", "ssh_target": "x"}, None, "local:r2", "/p",
                             runner=_fetch_runner(listing, blob_map))
    assert st["covered"] is True and st["files_stored"] == 0
    assert conn.execute("SELECT COUNT(*) FROM repo_files").fetchone()[0] == 0


def test_fetch_repo_files_truncated_blob_not_stored(tmp_path):
    # a mid-stream failure can hand back FEWER bytes than the ls-tree size for the last
    # blob; storing it under its full blob_sha would be permanent corruption (the
    # incremental check would never retry). The size guard must skip it -> next run retries.
    conn = _db(tmp_path)
    listing = _lstree((SHA_README, 8, "README.md"), (SHA_APP, 12, "src/app.py"))
    blob_map = {SHA_README: b"# Title\n"}

    def truncating(target, key, remote_cmd, stdin_data, **kw):
        if "ls-tree" in stdin_data:
            return 0, listing, ""
        data = _batch_bytes([(SHA_README, blob_map[SHA_README])])
        data += f"{SHA_APP} blob 12\n".encode() + b"print("  # claims 12, delivers 6
        return 0, base64.b64encode(data).decode("ascii"), ""

    st = gs.fetch_repo_files(conn, {"name": "m", "ssh_target": "x"}, None, "local:r4", "/p",
                             runner=truncating)
    assert st["files_stored"] == 1  # the complete blob only
    assert conn.execute("SELECT COUNT(*) FROM repo_files WHERE path='src/app.py'"
                        ).fetchone()[0] == 0  # truncated blob NOT stored -> retried next run


def test_fetch_repo_files_failed_remote_is_not_covered(tmp_path):
    conn = _db(tmp_path)

    def dead(target, key, remote_cmd, stdin_data, **kw):
        return 255, "", "ssh: connect to host x port 22: Connection timed out"

    st = gs.fetch_repo_files(conn, {"name": "m", "ssh_target": "x"}, None, "local:r3", "/p",
                             runner=dead)
    assert st["covered"] is False and "timed out" in st["error"]
    assert conn.execute("SELECT COUNT(*) FROM repo_files").fetchone()[0] == 0


def _scan_record(relpath, remote, root, sha, subject):
    return gs.US.join([relpath, remote, root, sha, "dan@freepdx.com", "Dan",
                       "2026-02-01T00:00:00-08:00", "2026-02-01T00:00:00-08:00", subject])


def test_harvest_machine_file_fetches_only_local_only_repos(tmp_path):
    """End-to-end through harvest_machine: the local-only repo's files land in repo_files;
    the remote-having repo (mirror-covered) and the excluded local repo are NOT fetched."""
    conn = _db(tmp_path)
    scan_out = gs.RS + gs.RS.join([
        _scan_record("repoA", "https://github.com/danrichardson/repoa.git", "ra", "sa1",
                     "remote repo"),
        _scan_record("toolbox", "", "roottool", "st1", "local tool"),
        _scan_record("survey-smoketest7", "", "rootsurv", "ss1", "excluded local"),
    ])
    listing = _lstree((SHA_README, 8, "README.md"), (SHA_APP, 12, "src/app.py"))
    blob_map = {SHA_README: b"# Title\n", SHA_APP: b"print('hi')\n"}
    calls = []
    machine = {"name": "dev-windows", "ssh_target": "x", "src_root": "/c/Users/winadmin/src",
               "role": "dev"}
    res = gs.harvest_machine(conn, machine, key=None,
                             runner=_fetch_runner(listing, blob_map, calls, scan_out=scan_out),
                             now_utc="2026-07-12T00:00:00+00:00")
    assert res["contacted"] and res["added"] == 3
    assert res["file_repos"] == 1 and res["files_stored"] == 2 and res["files_unchanged"] == 0

    # files stored under the LOCAL-ONLY repo id; nothing for the remote or excluded repo
    repo_ids = {r[0] for r in conn.execute("SELECT DISTINCT repo_id FROM repo_files")}
    assert repo_ids == {"local:roottool"}
    # exactly one ls-tree pass, aimed at the local-only repo's path on this machine
    ls = [(cmd, s) for cmd, s in calls if "ls-tree" in s]
    assert len(ls) == 1
    assert ls[0][0] == 'bash -s -- "/c/Users/winadmin/src/toolbox"'
    # updated_utc stamped with the harvest run time
    assert conn.execute("SELECT DISTINCT updated_utc FROM repo_files").fetchone()[0] \
        == "2026-07-12T00:00:00+00:00"


def test_print_ssh_coverage_reports_covered_and_pending(tmp_path, capsys):
    conn = _db(tmp_path)
    # a pending local-only repo: has commits, no repo_files (its machine was offline)
    conn.execute("INSERT INTO repos(repo_id, canonical_name, is_excluded) "
                 "VALUES ('local:zzz','ztool',0)")
    conn.execute("INSERT INTO commits(sha, repo_id) VALUES ('zsha','local:zzz')")
    results = [
        {"machine": "dev-windows", "contacted": True, "added": 0, "seen": 0,
         "file_repos": 2, "files_stored": 5, "files_unchanged": 3, "error": None},
        {"machine": "dev-windows-2", "contacted": False, "added": 0, "seen": 0,
         "file_repos": 0, "files_stored": 0, "files_unchanged": 0, "error": "timeout"},
    ]
    gs._print_ssh_coverage(conn, results)
    out = capsys.readouterr().out
    assert ("repo_files: ssh-covered 2 repos (5 files stored, 3 unchanged), "
            "skipped 1 offline machines") in out
    assert "SSH file-fetch pending for 1 local-only repos" in out
