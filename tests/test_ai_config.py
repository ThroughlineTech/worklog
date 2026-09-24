"""Startup configuration snapshots and validation for AI routing tiers."""

from dataclasses import FrozenInstanceError

import pytest
from fastapi.testclient import TestClient

from worklog import cli, config, web


def _write_config(tmp_path, text):
    path = tmp_path / "worklog.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_ai_settings_defaults_for_existing_config(tmp_path):
    path = _write_config(tmp_path, '[hours]\nlocal_tz = "America/Los_Angeles"\n')
    settings = config.configure_ai(path)
    assert settings.generation_tier == "balanced"
    assert settings.narration_tier == "quick"
    with pytest.raises(FrozenInstanceError):
        settings.generation_tier = "smart"


def test_ai_settings_snapshot_changes_only_on_startup_reload(tmp_path, monkeypatch):
    path = _write_config(tmp_path, '[ai]\ngeneration_tier = "quick"\nnarration_tier = "balanced"\n')
    monkeypatch.setenv("WORKLOG_CONFIG", str(path))
    initial = config.configure_ai()
    path.write_text('[ai]\ngeneration_tier = "smart"\n', encoding="utf-8")
    assert config.ai_settings() is initial
    assert config.ai_settings().generation_tier == "quick"
    assert config.ai_settings().narration_tier == "balanced"
    restarted = config.configure_ai()
    assert restarted.generation_tier == "smart"
    assert restarted.narration_tier == "quick"


@pytest.mark.parametrize("section, expected_error", [
    ('ai = "smart"\n', "ai must be a TOML table"),
    ('[ai]\ngeneration_tier = "expensive"\n', "ai.generation_tier"),
    ('[ai]\nnarration_tier = "Smart"\n', "ai.narration_tier"),
    ('[ai]\ngeneration_tier = 2\n', "ai.generation_tier"),
    ('[ai]\nnarration_tier = ["quick"]\n', "ai.narration_tier"),
])
def test_invalid_settings_rejected_without_replacing_snapshot(tmp_path, section, expected_error):
    path = _write_config(tmp_path, '[ai]\ngeneration_tier = "quick"\n')
    initial = config.configure_ai(path)
    path.write_text(section, encoding="utf-8")
    with pytest.raises(ValueError, match=expected_error):
        config.configure_ai(path)
    assert config.ai_settings() is initial


def test_explicit_startup_reports_missing_config(tmp_path):
    with pytest.raises(FileNotFoundError):
        config.configure_ai(tmp_path / "missing.toml")


def test_library_initialization_loads_once(tmp_path, monkeypatch):
    path = _write_config(tmp_path, '[ai]\ngeneration_tier = "smart"\n')
    monkeypatch.setenv("WORKLOG_CONFIG", str(path))
    monkeypatch.setattr(config, "_ai_settings", None)
    initial = config.ai_settings()
    path.write_text('[ai]\ngeneration_tier = "quick"\n', encoding="utf-8")
    assert config.ai_settings() is initial
    assert initial.generation_tier == "smart"


def test_library_initialization_without_config_uses_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKLOG_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(config, "_ai_settings", None)
    assert config.ai_settings() == config.AISettings()


def test_cli_loads_ai_settings_before_each_command(tmp_path, monkeypatch):
    path = _write_config(tmp_path, '[ai]\ngeneration_tier = "quick"\n')
    monkeypatch.setenv("WORKLOG_CONFIG", str(path))
    observed = []

    def recent(args):
        observed.append(config.ai_settings().generation_tier)
        return 0

    monkeypatch.setattr(cli, "cmd_recent", recent)
    assert cli.main(["recent"]) == 0
    path.write_text('[ai]\ngeneration_tier = "balanced"\n', encoding="utf-8")
    assert cli.main(["recent"]) == 0
    assert observed == ["quick", "balanced"]


def test_cli_rejects_invalid_ai_settings_before_command(tmp_path, monkeypatch, capsys):
    path = _write_config(tmp_path, '[ai]\ngeneration_tier = "invalid"\n')
    monkeypatch.setenv("WORKLOG_CONFIG", str(path))

    def recent(args):
        pytest.fail("Command must not run with invalid AI settings")

    monkeypatch.setattr(cli, "cmd_recent", recent)
    with pytest.raises(SystemExit) as exc:
        cli.main(["recent"])
    assert exc.value.code == 2
    assert "ai.generation_tier" in capsys.readouterr().err


def test_web_loads_snapshot_on_lifespan_startup(tmp_path, monkeypatch):
    path = _write_config(tmp_path, '[ai]\ngeneration_tier = "quick"\n')
    monkeypatch.setenv("WORKLOG_CONFIG", str(path))
    with TestClient(web.app):
        initial = web.app.state.ai_settings
        assert initial.generation_tier == "quick"
        path.write_text('[ai]\ngeneration_tier = "balanced"\n', encoding="utf-8")
        assert config.ai_settings() is initial
    with TestClient(web.app):
        assert web.app.state.ai_settings.generation_tier == "balanced"


def test_web_rejects_invalid_ai_settings_at_startup(tmp_path, monkeypatch):
    path = _write_config(tmp_path, '[ai]\nnarration_tier = "invalid"\n')
    monkeypatch.setenv("WORKLOG_CONFIG", str(path))
    with pytest.raises(ValueError, match="ai.narration_tier"):
        with TestClient(web.app):
            pytest.fail("Web app must not start with invalid AI settings")
