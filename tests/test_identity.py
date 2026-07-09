"""1.2 - remote-URL normalization to a stable repo_id (Section 4.2)."""

from worklog import identity


def test_https_and_scp_and_ssh_normalize_equal():
    ids = {
        identity.normalize_remote("https://github.com/danrichardson/rejog-ios.git"),
        identity.normalize_remote("git@github.com:danrichardson/rejog-ios.git"),
        identity.normalize_remote("ssh://git@github.com/danrichardson/rejog-ios.git"),
        identity.normalize_remote("https://github.com/DanRichardson/Rejog-iOS"),  # case-fold
    }
    assert ids == {"github.com/danrichardson/rejog-ios"}


def test_strips_credentials_and_trailing_slash():
    assert identity.normalize_remote(
        "https://user:tok@github.com/throughlinetech/zoom-page-tl.git/"
    ) == "github.com/throughlinetech/zoom-page-tl"


def test_none_and_garbage():
    assert identity.normalize_remote(None) is None
    assert identity.normalize_remote("") is None
    assert identity.normalize_remote("NONE") is None


def test_canonical_name():
    assert identity.canonical_name(
        "https://github.com/danrichardson/rejog-ios.git") == "rejog-ios"
    # no remote -> fall back to a path basename
    assert identity.canonical_name(None, fallback="./src/loomwork") == "loomwork"
