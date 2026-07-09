"""Live smoke test - git_mirror's deferred live-discovery path (ticket 1.2 / 2.2).

Proves against the real GitHub API + real git transport (not mocked) that:
  - discover_repos correctly routes danrichardson (token owner, private repos via
    /user/repos), ThroughlineTech (org), and collaborator-gh (user, not org - 404 fallback).
  - ensure_mirror can actually clone a PRIVATE repo end-to-end using the token, without
    persisting the token to the mirror's git config.

Skipped unless GITHUB_TOKEN is set:

    GITHUB_TOKEN=... python3 -m pytest -q tests/test_harvest_git_mirror_live.py
"""

import os
import shutil

import pytest

from worklog import harvest_git_mirror as gm
from worklog import harvest_github as gh

TOKEN = os.environ.get("GITHUB_TOKEN")
ACCOUNTS = ["danrichardson", "ThroughlineTech", "collaborator-gh"]

pytestmark = pytest.mark.skipif(
    not TOKEN, reason="set GITHUB_TOKEN to run the live discovery/clone smoke test")


def test_discover_repos_live_counts_and_routing():
    got = gm.discover_repos(ACCOUNTS, TOKEN)
    by_owner: dict[str, list] = {}
    for repo in got:
        owner = repo["full_name"].split("/", 1)[0]
        by_owner.setdefault(owner, []).append(repo)

    # Sanity bounds as of 2026-07-08, not exact equality - accounts grow over time.
    assert len(by_owner.get("danrichardson", [])) >= 50, \
        "danrichardson repo count too low - private repos likely missing (owner routing broken)"
    assert len(by_owner.get("ThroughlineTech", [])) >= 6
    assert len(by_owner.get("collaborator-gh", [])) >= 1, \
        "collaborator-gh (user, not org) returned nothing - 404 fallback likely broken"


def test_ensure_mirror_live_clones_a_private_repo(tmp_path):
    # discover_repos (git_mirror's normalized view) drops the `private` flag, so pull the
    # raw GitHub objects directly to pick a private repo to prove the clone against.
    raw = gh.discover_repos(["danrichardson"], TOKEN)
    private = [r for r in raw if r.get("private") and r.get("clone_url")]
    assert private, "no private repos visible to this token - cannot prove a private clone"
    repo = private[0]

    mirror = tmp_path / "live-private.git"
    try:
        gm.ensure_mirror(repo["clone_url"], mirror, token=TOKEN)
        assert (mirror / "HEAD").exists()
        config_text = (mirror / "config").read_text(encoding="utf-8")
        assert TOKEN not in config_text
    finally:
        shutil.rmtree(mirror, ignore_errors=True)
