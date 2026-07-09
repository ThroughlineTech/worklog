"""The default HTTP fetchers retry transient statuses (Cloudflare/GitHub 403/429/5xx) with
backoff, but never retry a 404 - that drives endpoint fallback, not a retry."""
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
def test_fetch_retries_transient_403_then_succeeds(mod, monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=30):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _http_error(403)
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
