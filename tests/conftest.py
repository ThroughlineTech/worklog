"""Shared helpers for harvester tests: build real local git repos + bare mirrors."""

import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def example_worklog_config(monkeypatch, request):
    """Use example startup settings for app tests; preserve the seeded-corpus fixtures."""
    app_tests = {
        "test_ai_config.py", "test_cli.py", "test_web.py", "test_narration.py",
        "test_report_agent.py", "test_deep_dive.py", "test_profile.py",
    }
    if request.path.name in app_tests:
        from worklog import config

        monkeypatch.setattr(config, "_ai_settings", None)
        monkeypatch.setenv(
            "WORKLOG_CONFIG", str(Path(__file__).resolve().parents[1] / "worklog.toml.example")
        )


def _git(args, cwd, env=None):
    e = {
        "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(cwd), "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@x", "PATH": _path(),
    }
    if env:
        e.update(env)
    proc = subprocess.run(["git", *args], cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr}")
    return proc.stdout.strip()


def _path():
    import os
    return os.environ.get("PATH", "")


class RepoBuilder:
    """Minimal helper to create a working repo with controlled author/date, then mirror it."""

    def __init__(self, root: Path):
        self.root = root
        self.src = root / "src"
        self.src.mkdir(parents=True)
        _git(["init", "-b", "main"], self.src)
        _git(["config", "commit.gpgsign", "false"], self.src)

    def commit(self, filename, content, email, name, date_iso, subject, body=None):
        # A second -m becomes the commit BODY (git joins them subject\n\nbody); a single
        # blank line inside `body` survives git's default -m cleanup, so multi-paragraph
        # bodies round-trip. Backward-compatible: body=None commits subject-only as before.
        dest = self.src / filename
        dest.parent.mkdir(parents=True, exist_ok=True)  # allow nested paths (src/app.py, docs/x.md)
        dest.write_text(content, encoding="utf-8")
        _git(["add", "-A"], self.src)
        env = {"GIT_AUTHOR_DATE": date_iso, "GIT_COMMITTER_DATE": date_iso,
               "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
               "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
        args = ["commit", "-m", subject]
        if body is not None:
            args += ["-m", body]
        _git(args, self.src, env=env)
        return _git(["rev-parse", "HEAD"], self.src)

    def merge_branch(self, base_file, email, name, date_iso):
        _git(["checkout", "-b", "feature"], self.src)
        sha = self.commit(base_file, "feature work\n", email, name, date_iso, "feature commit")
        _git(["checkout", "main"], self.src)
        env = {"GIT_AUTHOR_DATE": date_iso, "GIT_COMMITTER_DATE": date_iso,
               "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
               "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
        _git(["merge", "--no-ff", "-m", "merge feature", "feature"], self.src, env=env)
        merge_sha = _git(["rev-parse", "HEAD"], self.src)
        return sha, merge_sha

    def mirror(self, dest: Path):
        _git(["clone", "--mirror", str(self.src), str(dest)], self.root)
        return dest


@pytest.fixture
def repo_builder(tmp_path):
    return RepoBuilder(tmp_path / "build")
