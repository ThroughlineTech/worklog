from worklog import secrets


def test_load_env_parses_quotes_export_and_inline_comments(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join([
            "# hub secrets",
            "export PLANE_BASE_URL=https://plane.example # public base",
            "PLANE_API_TOKEN='plane-token'",
            'GITHUB_TOKEN="github-token"',
        ]),
        encoding="utf-8",
    )

    env = secrets.load_env(env_file)
    assert env["PLANE_BASE_URL"] == "https://plane.example"
    assert env["PLANE_API_TOKEN"] == "plane-token"
    assert env["GITHUB_TOKEN"] == "github-token"


def test_require_reports_missing_secret():
    try:
        secrets.require({"A": "x"}, "A", "B")
    except RuntimeError as e:
        assert "B" in str(e)
    else:
        raise AssertionError("missing secret should raise")
