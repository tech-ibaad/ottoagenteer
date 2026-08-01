"""Tests for the OAuth building blocks (PKCE, loopback capture, token calls).

No network and no browser: the token endpoint is a mounted httpx transport and
the callback is delivered by a plain TCP client.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from otto.auth.oauth import (
    REFRESH_MARGIN,
    LoopbackCallbackServer,
    TokenSet,
    build_authorize_url,
    decode_jwt_claims,
    exchange_token,
    generate_pkce,
    generate_state,
    jwt_expiry,
)
from otto.core.errors import AuthenticationError

CALLBACK_PATH = "/auth/callback"


def _jwt(claims: dict[str, object]) -> str:
    def seg(payload: dict[str, object]) -> str:
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg(claims)}.signature"


async def _free_port() -> int:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    server.close()
    await server.wait_closed()
    return port


async def _get(port: int, target: str) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET {target} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    await writer.drain()
    response = (await reader.read(4096)).decode("utf-8", "replace")
    writer.close()
    return response


# -- PKCE ---------------------------------------------------------------------


def test_pkce_pair_is_a_valid_s256_challenge() -> None:
    pair = generate_pkce()
    assert pair.method == "S256"
    assert 43 <= len(pair.verifier) <= 128  # RFC 7636 §4.1
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(pair.verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert pair.challenge == expected
    assert "=" not in pair.challenge and "+" not in pair.challenge
    assert generate_pkce().verifier != pair.verifier  # fresh each time


def test_state_is_unpredictable() -> None:
    assert len({generate_state() for _ in range(50)}) == 50


def test_build_authorize_url_drops_unset_params() -> None:
    url = build_authorize_url(
        issuer="https://auth.example/",
        path="/oauth/authorize",
        params={"client_id": "abc", "scope": "openid email", "nothing": None},
    )
    assert url.startswith("https://auth.example/oauth/authorize?")
    assert "client_id=abc" in url
    assert "scope=openid+email" in url
    assert "nothing" not in url


# -- id_token claims ----------------------------------------------------------


def test_decode_jwt_claims() -> None:
    token = _jwt({"email": "person@example.com", "n": 1})
    assert decode_jwt_claims(token)["email"] == "person@example.com"


def test_jwt_expiry_reads_a_valid_exp_claim() -> None:
    expires = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    actual = jwt_expiry(_jwt({"exp": expires}))
    assert actual is not None
    assert int(actual.timestamp()) == expires


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.b", "a.!!!.c"])
def test_decode_jwt_claims_tolerates_junk(token: str) -> None:
    assert decode_jwt_claims(token) == {}


# -- token freshness ----------------------------------------------------------


def test_token_needs_refresh_within_the_margin() -> None:
    assert TokenSet(access_token="t").needs_refresh is False
    soon = datetime.now(UTC) + REFRESH_MARGIN - timedelta(seconds=1)
    later = datetime.now(UTC) + REFRESH_MARGIN + timedelta(minutes=10)
    assert TokenSet(access_token="t", expires_at=soon).needs_refresh is True
    assert TokenSet(access_token="t", expires_at=later).needs_refresh is False


# -- loopback callback --------------------------------------------------------


async def test_callback_captures_the_code() -> None:
    port = await _free_port()
    server = LoopbackCallbackServer(
        host="127.0.0.1", port=port, path=CALLBACK_PATH, state="st4te"
    )
    await server.start()
    try:
        response = await _get(port, f"{CALLBACK_PATH}?code=the-code&state=st4te")
        assert "200 OK" in response
        assert await server.wait_for_code(timeout=5) == "the-code"
    finally:
        await server.aclose()


async def test_callback_rejects_a_state_mismatch() -> None:
    """A callback we did not start must not be able to inject a code."""
    port = await _free_port()
    server = LoopbackCallbackServer(
        host="127.0.0.1", port=port, path=CALLBACK_PATH, state="ours"
    )
    await server.start()
    try:
        response = await _get(port, f"{CALLBACK_PATH}?code=attacker&state=theirs")
        assert "400" in response
        with pytest.raises(AuthenticationError, match="No sign-in callback"):
            await server.wait_for_code(timeout=0.2)
    finally:
        await server.aclose()


async def test_callback_surfaces_a_provider_error() -> None:
    port = await _free_port()
    server = LoopbackCallbackServer(host="127.0.0.1", port=port, path=CALLBACK_PATH, state="s")
    await server.start()
    try:
        await _get(port, f"{CALLBACK_PATH}?error=access_denied&error_description=nope&state=s")
        with pytest.raises(AuthenticationError, match="access_denied"):
            await server.wait_for_code(timeout=5)
    finally:
        await server.aclose()


async def test_callback_ignores_other_paths() -> None:
    port = await _free_port()
    server = LoopbackCallbackServer(host="127.0.0.1", port=port, path=CALLBACK_PATH, state="s")
    await server.start()
    try:
        assert "404" in (await _get(port, "/favicon.ico")) or "400" in (
            await _get(port, "/favicon.ico")
        )
        with pytest.raises(AuthenticationError):
            await server.wait_for_code(timeout=0.2)
    finally:
        await server.aclose()


async def test_callback_times_out_without_a_redirect() -> None:
    port = await _free_port()
    server = LoopbackCallbackServer(host="127.0.0.1", port=port, path=CALLBACK_PATH, state="s")
    await server.start()
    try:
        with pytest.raises(AuthenticationError, match="within 0s"):
            await server.wait_for_code(timeout=0.05)
    finally:
        await server.aclose()


async def test_busy_port_is_a_clear_error() -> None:
    port = await _free_port()
    blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port)
    try:
        server = LoopbackCallbackServer(
            host="127.0.0.1", port=port, path=CALLBACK_PATH, state="s"
        )
        with pytest.raises(AuthenticationError, match="Cannot listen"):
            await server.start()
    finally:
        blocker.close()
        await blocker.wait_closed()


async def test_registered_fallback_port_is_used_when_primary_is_busy() -> None:
    primary = await _free_port()
    fallback = await _free_port()
    blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", primary)
    server = LoopbackCallbackServer(
        host="127.0.0.1",
        port=primary,
        fallback_port=fallback,
        path=CALLBACK_PATH,
        state="s",
    )
    try:
        await server.start()
        assert server.port == fallback
        assert "200 OK" in await _get(fallback, f"{CALLBACK_PATH}?code=c&state=s")
        assert await server.wait_for_code(timeout=5) == "c"
    finally:
        await server.aclose()
        blocker.close()
        await blocker.wait_closed()


# -- token endpoint -----------------------------------------------------------


def _client(handler) -> httpx.AsyncClient:  # type: ignore[no-untyped-def]
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_exchange_token_parses_the_response() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(
            200,
            json={
                "access_token": "at",
                "refresh_token": "rt",
                "id_token": _jwt({"email": "a@b.co"}),
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    async with _client(handler) as client:
        tokens = await exchange_token(
            client,
            url="https://auth.example/oauth/token",
            data={"grant_type": "authorization_code", "code": "c", "code_verifier": "v"},
        )

    assert tokens.access_token == "at"
    assert tokens.refresh_token == "rt"
    assert tokens.expires_at is not None
    assert tokens.expires_at > datetime.now(UTC) + timedelta(minutes=50)
    assert seen["code_verifier"] == "v"  # PKCE verifier is sent, no secret is
    assert "client_secret" not in seen
    assert "access_token" not in tokens.raw  # secrets are not kept in `raw`


async def test_exchange_token_reports_an_oauth_error_without_leaking() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "code expired",
                "internal": "sk-should-not-appear",
            },
        )

    async with _client(handler) as client:
        with pytest.raises(AuthenticationError) as excinfo:
            await exchange_token(client, url="https://auth.example/oauth/token", data={})
    message = str(excinfo.value)
    assert "invalid_grant" in message
    assert "code expired" in message
    assert "sk-should-not-appear" not in message


async def test_exchange_token_requires_an_access_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_type": "Bearer"})

    async with _client(handler) as client:
        with pytest.raises(AuthenticationError, match="no access_token"):
            await exchange_token(client, url="https://auth.example/oauth/token", data={})


async def test_exchange_token_handles_unreachable_endpoint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    async with _client(handler) as client:
        with pytest.raises(AuthenticationError, match="Could not reach"):
            await exchange_token(client, url="https://auth.example/oauth/token", data={})
