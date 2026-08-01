"""Shared fixtures for Otto's core test suite."""

from __future__ import annotations

import os

import pytest

from otto.config.settings import Settings
from otto.core.events import EventBus
from otto.memory.db import Database
from otto.memory.store import MemoryStores


@pytest.fixture(autouse=True)
def _no_ansi(monkeypatch):
    """Keep CLI output unstyled.

    A developer shell with FORCE_COLOR set would otherwise make Rich emit
    ANSI into captured output and break every string assertion.
    """
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("TERM", "dumb")


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "otto.db")
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def stores(db) -> MemoryStores:
    return MemoryStores(db)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """Hermetic environment: no OTTO_*/OPENAI_API_KEY vars, no real .env, and
    no chance of adopting the developer's actual `codex login` session."""
    for key in list(os.environ):
        if key.startswith("OTTO_") or key == "OPENAI_API_KEY":
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)  # Settings reads ./.env; tmp_path has none
    monkeypatch.setenv(
        "OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(tmp_path / "no-codex-session.json")
    )
    return tmp_path


@pytest.fixture
def settings(clean_env, tmp_path) -> Settings:
    return Settings(data_dir=tmp_path)
