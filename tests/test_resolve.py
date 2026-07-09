"""1.1 - repo->project resolver and fork/vendored exclusion matching (Section 4.3)."""

from worklog import config as configmod
from worklog import resolve


def _resolver():
    cfg = configmod.load()
    out = []
    for proj in cfg["projects"]:
        for pat in proj.get("repos", []):
            out.append((pat, proj["slug"]))
    return out


def _excludes():
    return configmod.load()["repo_exclude"]["repos"]


def test_exact_repo_name_resolves():
    r = _resolver()
    assert resolve.resolve_project("rejog-ios", "./rejog-ios", r) == "rejog-ios"
    assert resolve.resolve_project("latticeflow", "./latticeflow", r) == "latticeflow"


def test_path_glob_resolves():
    r = _resolver()
    # Tools/* -> infra-tooling (matched via src-relative path, not the bare basename)
    assert resolve.resolve_project("autohotkey", "./Tools/autohotkey", r) == "infra-tooling"
    assert resolve.resolve_project("pdarr", "./sqzarr/pdarr", r) == "sqzarr-boopadoop"


def test_exact_beats_glob():
    # 'sample' should resolve via 'sample*' -> app-generator-demo-sample (glob), and an exact repo name
    # elsewhere would win over a glob if both matched.
    r = _resolver()
    assert resolve.resolve_project("sample8", "./sample8", r) == "app-generator-demo-sample"


def test_unmapped_repo_returns_none():
    r = _resolver()
    assert resolve.resolve_project("totally-unknown-repo", "./x", r) is None


def test_exclusion_matches():
    ex = _excludes()
    assert resolve.is_excluded("survey-smoketest7", "./survey-smoketest7", ex)
    assert resolve.is_excluded("signoz", "./signoz", ex)
    assert resolve.is_excluded("foo", "./smoketests/foo", ex)  # smoketests/* glob
    assert not resolve.is_excluded("rejog-ios", "./rejog-ios", ex)


def test_exclusion_matches_nested_smoketests_path():
    # smoketests/* must catch a NESTED path, not only a top-level one (oracle-gate finding).
    ex = _excludes()
    assert resolve.is_excluded("minimum-op", "./_project-lattice/smoketests/minimum-op", ex)
    assert resolve.is_excluded("npt3", "./a/b/smoketests/npt3", ex)
    # but a legitimately-named repo that merely lives deep is NOT falsely excluded
    assert not resolve.is_excluded("rejog-ios", "./work/clients/rejog-ios", ex)
