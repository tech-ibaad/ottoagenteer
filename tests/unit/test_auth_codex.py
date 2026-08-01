"""Tests for the Codex (ChatGPT) OAuth provider and method selection.

The token endpoint is faked at the `exchange_token` seam; no browser is ever
opened and no real credential file is read (`clean_env` points the Codex CLI
path at a tmp file).
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from otto.auth.base import AuthMethod, Credentials
from otto.auth.codex_auth import CodexOAuthProvider
from otto.auth.oauth import PKCEPair, TokenSet
from otto.auth.openai_login import OpenAIAuth
from otto.auth.store import CredentialStore
from otto.config.settings import Settings
from otto.core.errors import AuthenticationError


def _jwt(claims: dict[str, Any]) -> str:
    def seg(payload: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


ID_TOKEN = _jwt(
    {
        "email": "person@example.com",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct-123",
            "chatgpt_plan_type": "plus",
        },
    }
)


@pytest.fixture
def store(tmp_path: Path) -> CredentialStore:
    return CredentialStore(tmp_path / "credentials.json")


@pytest.fixture
def codex(settings: Settings, store: CredentialStore) -> CodexOAuthProvider:
    return CodexOAuthProvider(settings, store)


def _fake_exchange(monkeypatch: pytest.MonkeyPatch, tokens: TokenSet) -> list[dict[str, str]]:
    """Capture token-endpoint calls instead of making them."""
    calls: list[dict[str, str]] = []

    async def fake(
        client: Any, *, url: str, data: dict[str, str], json_body: bool = False
    ) -> TokenSet:
        calls.append({**data, "url": url, "json_body": str(json_body)})
        return tokens

    monkeypatch.setattr("otto.auth.codex_auth.exchange_token", fake)
    return calls


# -- login --------------------------------------------------------------------


async def test_start_login_builds_a_pkce_authorize_url(codex: CodexOAuthProvider) -> None:
    flow = await codex.start_login()
    try:
        url = flow.authorize_url
        assert url.startswith("https://auth.openai.com/oauth/authorize?")
        assert "response_type=code" in url
        assert "code_challenge_method=S256" in url
        assert "code_challenge=" in url
        assert "client_secret" not in url  # public client
        assert "scope=openid+profile+email+offline_access" in url
        assert "api.connectors.read" in url
        assert "api.connectors.invoke" in url
        assert "codex_cli_simplified_flow=true" in url
        assert "originator=codex_cli_rs" in url
        assert "redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback" in url
    finally:
        await flow.cancel()


async def test_exchange_code_persists_and_extracts_claims(
    codex: CodexOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    expires = datetime.now(UTC) + timedelta(hours=1)
    calls = _fake_exchange(
        monkeypatch,
        TokenSet(access_token="at", refresh_token="rt", id_token=ID_TOKEN, expires_at=expires),
    )

    credentials = await codex.exchange_code("the-code", PKCEPair(verifier="v", challenge="c"))

    assert credentials.method is AuthMethod.OAUTH
    assert credentials.access_token == "at"
    assert credentials.extra["account_id"] == "acct-123"
    assert credentials.extra["plan"] == "plus"
    assert credentials.extra["email"] == "person@example.com"
    assert calls[0]["grant_type"] == "authorization_code"
    assert calls[0]["code_verifier"] == "v"
    assert calls[0]["url"] == "https://auth.openai.com/oauth/token"

    # Persisted under its own provider slot, so an API key can coexist.
    stored = codex._store.load("openai_codex")  # noqa: SLF001
    assert stored is not None
    assert stored.access_token == "at"


async def test_get_credentials_without_a_session(codex: CodexOAuthProvider) -> None:
    with pytest.raises(AuthenticationError, match="Not signed in with ChatGPT"):
        await codex.get_credentials()


# -- refresh ------------------------------------------------------------------


async def test_expiring_session_is_refreshed(
    codex: CodexOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex._store.save(  # noqa: SLF001
        Credentials(
            provider="openai_codex",
            method=AuthMethod.OAUTH,
            access_token="old",
            refresh_token="rt",
            expires_at=datetime.now(UTC) + timedelta(seconds=30),  # inside the margin
            extra={"source": "oauth"},
        )
    )
    calls = _fake_exchange(
        monkeypatch,
        TokenSet(
            access_token="new",
            id_token=ID_TOKEN,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ),
    )

    credentials = await codex.get_credentials()

    assert credentials.access_token == "new"
    assert calls[0]["grant_type"] == "refresh_token"
    assert calls[0]["refresh_token"] == "rt"
    assert calls[0]["json_body"] == "True"
    # The response omitted a refresh token, so the old one is kept.
    assert credentials.refresh_token == "rt"
    assert codex._store.load("openai_codex").access_token == "new"  # noqa: SLF001


async def test_fresh_session_is_not_refreshed(
    codex: CodexOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex._store.save(  # noqa: SLF001
        Credentials(
            provider="openai_codex",
            method=AuthMethod.OAUTH,
            access_token="good",
            refresh_token="rt",
            expires_at=datetime.now(UTC) + timedelta(hours=5),
            extra={"source": "oauth"},
        )
    )
    calls = _fake_exchange(monkeypatch, TokenSet(access_token="unused"))

    credentials = await codex.get_credentials()

    assert credentials.access_token == "good"
    assert calls == []


async def test_expired_session_without_a_refresh_token_asks_for_a_new_login(
    codex: CodexOAuthProvider,
) -> None:
    codex._store.save(  # noqa: SLF001
        Credentials(
            provider="openai_codex",
            method=AuthMethod.OAUTH,
            access_token="stale",
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
            extra={"source": "oauth"},
        )
    )
    with pytest.raises(AuthenticationError, match="expired"):
        await codex.get_credentials()


# -- adopting a `codex login` session -----------------------------------------


def _write_codex_cli_session(path: Path, **tokens: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "OPENAI_API_KEY": None,
        "tokens": {
            "access_token": "cli-at",
            "refresh_token": "cli-rt",
            "id_token": ID_TOKEN,
            "account_id": "acct-123",
            **tokens,
        },
        "last_refresh": "2026-07-31T00:00:00Z",
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


async def test_adopts_an_existing_codex_cli_session(
    clean_env: Path, store: CredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_path = clean_env / ".codex" / "auth.json"
    _write_codex_cli_session(auth_path)
    monkeypatch.setenv("OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(auth_path))
    provider = CodexOAuthProvider(Settings(data_dir=clean_env), store)

    adopted = provider.stored_credentials()
    assert adopted is not None
    assert adopted.access_token == "cli-at"
    assert adopted.extra["source"] == "codex_cli"
    assert adopted.extra["account_id"] == "acct-123"

    # An adopted session has no known expiry, so it is refreshed on first use
    # and the result is written to Otto's store — never back to Codex's file.
    calls = _fake_exchange(
        monkeypatch,
        TokenSet(
            access_token="refreshed",
            refresh_token="cli-rt",
            id_token=ID_TOKEN,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ),
    )
    credentials = await provider.get_credentials()
    assert credentials.access_token == "refreshed"
    assert calls[0]["grant_type"] == "refresh_token"
    assert json.loads(auth_path.read_text())["tokens"]["access_token"] == "cli-at"


async def test_adoption_can_be_switched_off(
    clean_env: Path, store: CredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_path = clean_env / ".codex" / "auth.json"
    _write_codex_cli_session(auth_path)
    monkeypatch.setenv("OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(auth_path))
    monkeypatch.setenv("OTTO_AUTH__REUSE_CODEX_CLI_LOGIN", "false")
    provider = CodexOAuthProvider(Settings(data_dir=clean_env), store)
    assert provider.stored_credentials() is None


async def test_unreadable_codex_cli_file_is_ignored(
    clean_env: Path, store: CredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_path = clean_env / ".codex" / "auth.json"
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    auth_path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(auth_path))
    provider = CodexOAuthProvider(Settings(data_dir=clean_env), store)
    assert provider.stored_credentials() is None


async def test_codex_cli_file_without_tokens_is_ignored(
    clean_env: Path, store: CredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_path = clean_env / ".codex" / "auth.json"
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    auth_path.write_text(json.dumps({"OPENAI_API_KEY": "sk-x"}), encoding="utf-8")
    monkeypatch.setenv("OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(auth_path))
    provider = CodexOAuthProvider(Settings(data_dir=clean_env), store)
    assert provider.stored_credentials() is None


# -- activation ---------------------------------------------------------------


async def test_activate_points_the_sdk_at_the_codex_backend(
    codex: CodexOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[Any] = []
    tracing: list[bool] = []
    monkeypatch.setattr(
        "otto.auth.codex_auth.set_default_openai_client",
        lambda client, use_for_tracing: clients.append((client, use_for_tracing)),
    )
    monkeypatch.setattr(
        "otto.auth.codex_auth.set_tracing_disabled", lambda value: tracing.append(value)
    )

    codex.activate(
        Credentials(
            provider="openai_codex",
            method=AuthMethod.OAUTH,
            access_token="at",
            extra={"account_id": "acct-123"},
        )
    )

    (client, use_for_tracing) = clients[0]
    assert str(client.base_url).rstrip("/") == "https://chatgpt.com/backend-api/codex"
    assert client.default_headers["chatgpt-account-id"] == "acct-123"
    # Tracing needs an api.openai.com key an OAuth session does not have.
    assert use_for_tracing is False
    assert tracing == [True]


async def test_activate_without_a_token_is_refused(codex: CodexOAuthProvider) -> None:
    with pytest.raises(AuthenticationError, match="without an access token"):
        codex.activate(
            Credentials(provider="openai_codex", method=AuthMethod.OAUTH, access_token=None)
        )


# -- method selection ---------------------------------------------------------


@pytest.fixture
def both(settings: Settings, store: CredentialStore) -> OpenAIAuth:
    return OpenAIAuth(settings, store)


def _save_session(store: CredentialStore) -> None:
    store.save(
        Credentials(
            provider="openai_codex",
            method=AuthMethod.OAUTH,
            access_token="at",
            refresh_token="rt",
            expires_at=datetime.now(UTC) + timedelta(hours=5),
            extra={"source": "oauth", "email": "person@example.com", "plan": "plus"},
        )
    )


async def test_auto_prefers_an_api_key(both: OpenAIAuth, store: CredentialStore) -> None:
    """The documented path wins when both are available."""
    both._settings.openai.api_key = SecretStr("sk-" + "x" * 40)  # noqa: SLF001
    _save_session(store)
    credentials = await both.get_credentials()
    assert credentials.method is AuthMethod.API_KEY


async def test_auto_falls_back_to_a_chatgpt_session(
    both: OpenAIAuth, store: CredentialStore
) -> None:
    _save_session(store)
    credentials = await both.get_credentials()
    assert credentials.method is AuthMethod.OAUTH
    assert credentials.access_token == "at"


async def test_auto_with_nothing_names_both_remedies(both: OpenAIAuth) -> None:
    with pytest.raises(AuthenticationError) as excinfo:
        await both.get_credentials()
    message = str(excinfo.value)
    assert "otto auth login" in message
    assert "--codex" in message


async def test_method_can_be_pinned_to_codex(
    clean_env: Path, store: CredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTTO_AUTH__METHOD", "codex_oauth")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "x" * 40)
    auth = OpenAIAuth(Settings(data_dir=clean_env), store)
    # Pinned to OAuth: the API key in the environment is ignored...
    with pytest.raises(AuthenticationError, match="Not signed in with ChatGPT"):
        await auth.get_credentials()
    _save_session(store)
    assert (await auth.get_credentials()).method is AuthMethod.OAUTH


async def test_method_can_be_pinned_to_api_key(
    clean_env: Path, store: CredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTTO_AUTH__METHOD", "api_key")
    _save_session(store)
    auth = OpenAIAuth(Settings(data_dir=clean_env), store)
    with pytest.raises(AuthenticationError, match="No OpenAI API key"):
        await auth.get_credentials()


async def test_activate_dispatches_on_the_credential_method(
    both: OpenAIAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys: list[str] = []
    monkeypatch.setattr("otto.auth.openai_auth.set_default_openai_key", keys.append)
    monkeypatch.setattr(
        "otto.auth.codex_auth.set_default_openai_client",
        lambda client, use_for_tracing: keys.append("codex-client"),
    )
    monkeypatch.setattr("otto.auth.codex_auth.set_tracing_disabled", lambda value: None)

    both.activate(
        Credentials(provider="openai", method=AuthMethod.API_KEY, api_key="sk-" + "x" * 40)
    )
    both.activate(
        Credentials(provider="openai_codex", method=AuthMethod.OAUTH, access_token="at")
    )
    assert keys == ["sk-" + "x" * 40, "codex-client"]


def test_describe_reports_both_and_redacts(both: OpenAIAuth, store: CredentialStore) -> None:
    both._settings.openai.api_key = SecretStr("sk-proj-" + "z" * 40)  # noqa: SLF001
    _save_session(store)
    described = both.describe()
    assert described["method"] == "auto"
    assert described["api_key_source"] == "settings"
    assert described["api_key"] == "sk-pro…"
    assert "z" * 40 not in json.dumps(described)
    assert described["codex_session"] == "oauth"
    assert described["codex_account"] == "person@example.com"
    assert described["codex_plan"] == "plus"


def test_logout_can_target_one_method(both: OpenAIAuth, store: CredentialStore) -> None:
    store.save(
        Credentials(provider="openai", method=AuthMethod.API_KEY, api_key="sk-" + "x" * 40)
    )
    _save_session(store)

    both.logout(api_key=False, codex=True)
    assert store.load("openai_codex") is None
    assert store.load("openai") is not None

    both.logout()
    assert store.load("openai") is None
