"""Tests for otto.config.settings."""

from __future__ import annotations

from otto.config.settings import Settings, load_settings
from otto.core.approval import ApprovalPolicy


def test_defaults(settings: Settings, tmp_path):
    assert settings.data_dir == tmp_path
    assert settings.log_level == "INFO"
    assert settings.openai.api_key is None
    assert settings.approval.policy is ApprovalPolicy.ALWAYS_ASK


def test_env_nesting(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("OTTO_OPENAI__DEFAULT_MODEL", "gpt-test-1")
    monkeypatch.setenv("OTTO_OPENAI__API_KEY", "sk-nested-secret")
    monkeypatch.setenv("OTTO_APPROVAL__POLICY", "deny_all")
    monkeypatch.setenv("OTTO_LOG_LEVEL", "DEBUG")
    settings = Settings(data_dir=tmp_path)
    assert settings.openai.default_model == "gpt-test-1"
    assert settings.openai.api_key.get_secret_value() == "sk-nested-secret"
    assert settings.approval.policy is ApprovalPolicy.DENY_ALL
    assert settings.log_level == "DEBUG"


def test_secret_redaction_in_repr(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("OTTO_OPENAI__API_KEY", "sk-super-secret-value")
    monkeypatch.setenv("OTTO_HEYGEN__API_KEY", "hg-super-secret-value")
    settings = Settings(data_dir=tmp_path)
    rendered = repr(settings) + str(settings) + repr(settings.openai) + repr(settings.heygen)
    assert "sk-super-secret-value" not in rendered
    assert "hg-super-secret-value" not in rendered
    assert "**********" in repr(settings.openai)


def test_path_properties(settings: Settings, tmp_path):
    assert settings.db_path == tmp_path / "otto.db"
    assert settings.log_file == tmp_path / "otto.log.jsonl"


def test_load_settings_from_env_file(clean_env, tmp_path):
    env_file = tmp_path / "custom.env"
    env_file.write_text(
        "OTTO_LOG_LEVEL=WARNING\n"
        "OTTO_DB_FILENAME=custom.db\n"
        "OTTO_OPENAI__DEFAULT_MODEL=gpt-from-file\n"
        "OTTO_CLAY__WEBHOOK_URL=https://clay.example/hook\n",
        encoding="utf-8",
    )
    settings = load_settings(env_file=env_file)
    assert settings.log_level == "WARNING"
    assert settings.db_filename == "custom.db"
    assert settings.openai.default_model == "gpt-from-file"
    assert settings.clay.webhook_url == "https://clay.example/hook"
    assert settings.db_path.name == "custom.db"


def test_load_settings_default(clean_env, tmp_path):
    # No .env in cwd (chdir'd to tmp_path), no OTTO_* vars: pure defaults.
    settings = load_settings()
    assert settings.openai.default_model == "gpt-5.2"
    assert settings.composio.api_key is None


# -- model resolution and cost estimation -------------------------------------


def test_model_for_prefers_the_most_specific_override(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("OTTO_OPENAI__DEFAULT_MODEL", "base-model")
    monkeypatch.setenv("OTTO_OPENAI__MANAGER_MODEL", "manager-model")
    monkeypatch.setenv("OTTO_OPENAI__AGENT_MODELS", '{"lead_finder": "cheap-model"}')
    settings = Settings(data_dir=tmp_path)

    assert settings.openai.model_for("lead_finder") == "cheap-model"
    assert settings.openai.model_for("manager") == "manager-model"
    assert settings.openai.model_for("outreach_manager") == "manager-model"
    assert settings.openai.model_for("email_outreach") == "base-model"


def test_model_for_falls_back_to_default(settings: Settings):
    assert settings.openai.model_for("manager") == settings.openai.default_model
    assert settings.openai.model_for("anything") == settings.openai.default_model


def test_estimate_cost_is_none_when_unpriced(settings: Settings):
    """An unpriced run must not be reported as free."""
    assert settings.openai.estimate_cost(1_000_000, 1_000_000) is None


def test_estimate_cost(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("OTTO_OPENAI__PRICE_INPUT_PER_MTOK", "1.25")
    monkeypatch.setenv("OTTO_OPENAI__PRICE_OUTPUT_PER_MTOK", "10")
    settings = Settings(data_dir=tmp_path)
    assert settings.openai.estimate_cost(1_000_000, 100_000) == 2.25
    assert settings.openai.estimate_cost(0, 0) == 0.0


def test_approval_defaults_fail_closed_after_a_timeout(settings: Settings):
    """A reviewer who walks away must not wedge a run forever."""
    assert settings.approval.timeout_seconds == 1800.0
    assert settings.approval.auto_approve_actions == []


def test_auto_approve_actions_from_env(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("OTTO_APPROVAL__AUTO_APPROVE_ACTIONS", '["elevenlabs.*"]')
    settings = Settings(data_dir=tmp_path)
    assert settings.approval.auto_approve_actions == ["elevenlabs.*"]
