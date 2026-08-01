"""Tests for otto.auth (Credentials, CredentialStore, OpenAIAuthProvider)."""

from __future__ import annotations

import stat
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr

from otto.auth.base import AuthMethod, Credentials
from otto.auth.openai_auth import OpenAIAuthProvider
from otto.auth.store import CredentialStore
from otto.core.errors import AuthenticationError


def _creds(**overrides) -> Credentials:
    defaults = {
        "provider": "openai",
        "method": AuthMethod.API_KEY,
        "api_key": "sk-proj-" + "x" * 40,
    }
    return Credentials(**{**defaults, **overrides})


class TestCredentials:
    def test_is_expired(self):
        assert _creds().is_expired is False
        future = datetime.now(UTC) + timedelta(hours=1)
        past = datetime.now(UTC) - timedelta(seconds=1)
        assert _creds(expires_at=future).is_expired is False
        assert _creds(expires_at=past).is_expired is True

    def test_redacted(self):
        creds = _creds(access_token="tok-secret-value")
        view = creds.redacted()
        assert view["provider"] == "openai"
        assert view["method"] == "api_key"
        assert view["api_key"] == "sk-pro…"
        assert view["access_token"] == "tok-se…"
        assert creds.api_key not in str(view)


class TestCredentialStore:
    def test_save_load_round_trip(self, tmp_path):
        store = CredentialStore(tmp_path / "credentials.json")
        expires = datetime.now(UTC) + timedelta(days=30)
        store.save(_creds(refresh_token="rt", expires_at=expires, extra={"source": "test"}))

        loaded = store.load("openai")
        assert loaded is not None
        assert loaded.api_key == "sk-proj-" + "x" * 40
        assert loaded.method is AuthMethod.API_KEY
        assert loaded.refresh_token == "rt"
        assert loaded.expires_at == expires
        assert loaded.extra == {"source": "test"}
        assert store.load("anthropic") is None

    def test_file_mode_0600(self, tmp_path):
        path = tmp_path / "credentials.json"
        CredentialStore(path).save(_creds())
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_corrupt_file_raises(self, tmp_path):
        path = tmp_path / "credentials.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(AuthenticationError, match="Cannot read"):
            CredentialStore(path).load("openai")

    def test_unsupported_version_raises(self, tmp_path):
        path = tmp_path / "credentials.json"
        path.write_text('{"version": 99, "providers": {}}', encoding="utf-8")
        with pytest.raises(AuthenticationError, match="version"):
            CredentialStore(path).load("openai")

    def test_delete(self, tmp_path):
        store = CredentialStore(tmp_path / "credentials.json")
        store.save(_creds())
        store.delete("openai")
        assert store.load("openai") is None


@pytest.fixture
def provider(settings, tmp_path):
    return OpenAIAuthProvider(settings, CredentialStore(tmp_path / "credentials.json"))


class TestOpenAIAuthProvider:
    def test_resolve_env_wins(self, provider, monkeypatch):
        provider._settings.openai.api_key = SecretStr("sk-from-settings")
        provider._store.save(_creds(api_key="sk-from-store"))
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
        assert provider._resolve_key() == ("sk-from-env", "environment")

    def test_resolve_settings_beats_store(self, provider):
        provider._settings.openai.api_key = SecretStr("sk-from-settings")
        provider._store.save(_creds(api_key="sk-from-store"))
        assert provider._resolve_key() == ("sk-from-settings", "settings")

    def test_resolve_store(self, provider):
        provider._store.save(_creds(api_key="sk-from-store"))
        assert provider._resolve_key() == ("sk-from-store", "credential_store")

    def test_resolve_none(self, provider):
        assert provider._resolve_key() == (None, "none")

    async def test_get_credentials_raises_when_unset(self, provider):
        with pytest.raises(AuthenticationError, match="No OpenAI API key"):
            await provider.get_credentials()

    async def test_get_credentials_from_env(self, provider, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
        creds = await provider.get_credentials()
        assert creds.api_key == "sk-from-env"
        assert creds.extra["source"] == "environment"

    async def test_validate_short_key_false_without_network(self, provider):
        assert await provider.validate(_creds(api_key="sk-short")) is False
        assert await provider.validate(_creds(api_key=None)) is False

    async def test_login_with_api_key_persists(self, provider, monkeypatch):
        async def fake_validate(credentials):
            return True

        monkeypatch.setattr(provider, "validate", fake_validate)
        creds = await provider.login_with_api_key("  sk-proj-" + "y" * 40 + "  ")
        assert creds.api_key == "sk-proj-" + "y" * 40  # stripped
        stored = provider._store.load("openai")
        assert stored is not None
        assert stored.api_key == creds.api_key

    async def test_login_with_bad_key_does_not_persist(self, provider, monkeypatch):
        async def fake_validate(credentials):
            return False

        monkeypatch.setattr(provider, "validate", fake_validate)
        with pytest.raises(AuthenticationError, match="rejected"):
            await provider.login_with_api_key("sk-bad")
        assert provider._store.load("openai") is None
