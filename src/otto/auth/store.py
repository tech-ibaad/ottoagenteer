"""Credential persistence.

Credentials are stored per-provider in ``<data_dir>/credentials.json``
with ``0600`` permissions. This is deliberately dependency-free (no
keyring), predictable, and easy to audit; the file format is versioned so
a keyring backend can be added behind the same interface later.
"""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from otto.auth.base import AuthMethod, Credentials
from otto.core.errors import AuthenticationError

_FORMAT_VERSION = 1


class CredentialStore:
    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self, provider: str) -> Credentials | None:
        data = self._read_all()
        raw = data.get(provider)
        if raw is None:
            return None
        try:
            return Credentials(
                provider=provider,
                method=AuthMethod(raw["method"]),
                api_key=raw.get("api_key"),
                access_token=raw.get("access_token"),
                refresh_token=raw.get("refresh_token"),
                expires_at=(
                    datetime.fromisoformat(raw["expires_at"]) if raw.get("expires_at") else None
                ),
                extra=raw.get("extra", {}),
            )
        except (KeyError, ValueError) as exc:
            raise AuthenticationError(
                f"Corrupt credential entry for {provider!r} in {self._path}",
                context={"error": str(exc)},
            ) from exc

    def save(self, credentials: Credentials) -> None:
        data = self._read_all()
        data[credentials.provider] = {
            "method": credentials.method.value,
            "api_key": credentials.api_key,
            "access_token": credentials.access_token,
            "refresh_token": credentials.refresh_token,
            "expires_at": (
                credentials.expires_at.isoformat() if credentials.expires_at else None
            ),
            "extra": credentials.extra,
        }
        self._write_all(data)

    def delete(self, provider: str) -> None:
        data = self._read_all()
        if data.pop(provider, None) is not None:
            self._write_all(data)

    def _read_all(self) -> dict[str, dict[str, Any]]:
        if not self._path.exists():
            return {}
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AuthenticationError(
                f"Cannot read credential store at {self._path}", context={"error": str(exc)}
            ) from exc
        if payload.get("version") != _FORMAT_VERSION:
            raise AuthenticationError(
                f"Unsupported credential store version in {self._path}; "
                f"expected {_FORMAT_VERSION}, got {payload.get('version')!r}"
            )
        providers = payload.get("providers", {})
        return providers if isinstance(providers, dict) else {}

    def _write_all(self, providers: dict[str, dict[str, object]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": _FORMAT_VERSION, "providers": providers}
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)  # 0600 before it holds secrets at final path
        os.replace(tmp, self._path)
