"""The default HTTP fetchers retry genuinely-transient statuses (429/5xx) with backoff, but
never retry a 404. 403 handling diverges: GitHub retries it (secondary rate limit), Plane does
NOT (a 403 there is a permanent per-project authorization denial, skipped by list_work_items)."""
import json
import urllib.error

import pytest

from worklog import harvest_github as gh
from worklog import harvest_plane as hp


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code):
    return urllib.error.HTTPError("http://x", code, "err", {"Retry-After": "0"}, None)


@pytest.mark.parametrize("mod", [hp, gh])
def test_fetch_retries_transient_503_then_succeeds(mod, monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=30):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _http_error(503)
        return _Resp({"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    assert mod._default_fetch_json("http://x", "tok") == {"ok": True}
    assert calls["n"] == 3


@pytest.mark.parametrize("mod", [hp, gh])
def test_fetch_does_not_retry_404(mod, monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=30):
        calls["n"] += 1
        raise _http_error(404)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    with pytest.raises(urllib.error.HTTPError):
        mod._default_fetch_json("http://x", "tok")
    assert calls["n"] == 1


@pytest.mark.parametrize("mod", [hp, gh])
def test_fetch_gives_up_after_max_attempts(mod, monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=30):
        calls["n"] += 1
        raise _http_error(503)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    with pytest.raises(urllib.error.HTTPError):
        mod._default_fetch_json("http://x", "tok")
    assert calls["n"] == mod.RETRY_ATTEMPTS


def test_github_retries_403_secondary_rate_limit(monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=30):
        calls["n"] += 1
        if calls["n"] < 2:
            raise _http_error(403)
        return _Resp({"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(gh.time, "sleep", lambda s: None)
    assert gh._default_fetch_json("http://x", "tok") == {"ok": True}
    assert calls["n"] == 2
    assert 403 in gh.RETRY_STATUSES


def test_plane_does_not_retry_403(monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=30):
        calls["n"] += 1
        raise _http_error(403)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(hp.time, "sleep", lambda s: None)
    with pytest.raises(urllib.error.HTTPError):
        hp._default_fetch_json("http://x", "tok")
    assert calls["n"] == 1  # 403 raised immediately so list_work_items can skip the project
    assert 403 not in hp.RETRY_STATUSES
