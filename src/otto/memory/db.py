"""SQLite database engine (aiosqlite) with ordered migrations.

Domain objects are stored as JSON documents alongside indexed columns for
the fields we query on. ``PRAGMA user_version`` tracks the schema version;
migrations are append-only.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import TracebackType
from typing import Self

import aiosqlite

from otto.core.errors import MemoryError_

MIGRATIONS: list[str] = [
    # v1 — initial schema
    """
    CREATE TABLE leads (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        email TEXT,
        company TEXT,
        data TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX idx_leads_status ON leads(status);
    CREATE UNIQUE INDEX idx_leads_email ON leads(email) WHERE email IS NOT NULL;

    CREATE TABLE campaigns (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        data TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE messages (
        id TEXT PRIMARY KEY,
        lead_id TEXT NOT NULL REFERENCES leads(id),
        campaign_id TEXT,
        channel TEXT NOT NULL,
        status TEXT NOT NULL,
        data TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_messages_lead ON messages(lead_id);
    CREATE INDEX idx_messages_status ON messages(status);

    CREATE TABLE video_jobs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        data TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE research_findings (
        id TEXT PRIMARY KEY,
        topic TEXT NOT NULL,
        data TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE approval_audit (
        id TEXT PRIMARY KEY,
        action TEXT NOT NULL,
        decision TEXT NOT NULL,
        requested_by TEXT NOT NULL,
        data TEXT NOT NULL,
        resolved_at TEXT NOT NULL
    );

    CREATE TABLE kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # v2 — suppression list, run/usage ledger, external spend ledger
    """
    CREATE TABLE suppressions (
        target TEXT NOT NULL,
        channel TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        PRIMARY KEY (target, channel)
    );

    CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        goal TEXT NOT NULL,
        session_id TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        requests INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL,
        error TEXT
    );
    CREATE INDEX idx_runs_started ON runs(started_at);

    CREATE TABLE spend (
        id TEXT PRIMARY KEY,
        service TEXT NOT NULL,
        action TEXT NOT NULL,
        units REAL NOT NULL,
        unit TEXT NOT NULL,
        cost_usd REAL,
        created_at TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX idx_spend_service ON spend(service);
    """,
    # v3 — send ledger (rate limiting), campaign sequences, enrolments
    """
    CREATE TABLE sends (
        id TEXT PRIMARY KEY,
        channel TEXT NOT NULL,
        target TEXT NOT NULL,
        domain TEXT,
        message_id TEXT,
        sent_at TEXT NOT NULL
    );
    CREATE INDEX idx_sends_channel_time ON sends(channel, sent_at);
    CREATE INDEX idx_sends_domain_time ON sends(domain, sent_at);

    CREATE TABLE campaign_steps (
        id TEXT PRIMARY KEY,
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        step_number INTEGER NOT NULL,
        channel TEXT NOT NULL,
        delay_days REAL NOT NULL DEFAULT 0,
        instruction TEXT NOT NULL,
        stop_on_reply INTEGER NOT NULL DEFAULT 1
    );
    CREATE UNIQUE INDEX idx_steps_campaign_number
        ON campaign_steps(campaign_id, step_number);

    CREATE TABLE enrolments (
        id TEXT PRIMARY KEY,
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        lead_id TEXT NOT NULL REFERENCES leads(id),
        state TEXT NOT NULL,
        current_step INTEGER NOT NULL DEFAULT 0,
        due_at TEXT,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX idx_enrolment_campaign_lead ON enrolments(campaign_id, lead_id);
    CREATE INDEX idx_enrolment_due ON enrolments(state, due_at);
    """,
]


class Database:
    """Async SQLite handle. One instance per app; serialise writes via
    aiosqlite's internal single connection."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path) if isinstance(path, str) else path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise MemoryError_("Database is not connected; call connect() first")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        await self._migrate()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialise a write and commit it atomically.

        All writes go through here. Without it, two tasks sharing the single
        connection can interleave statements and one task's ``commit()`` can
        flush the other's half-written state.
        """
        conn = self.connection
        async with self._lock:
            try:
                yield conn
            except BaseException:
                await conn.rollback()
                raise
            else:
                await conn.commit()

    async def _migrate(self) -> None:
        conn = self.connection
        async with self._lock:
            cursor = await conn.execute("PRAGMA user_version")
            row = await cursor.fetchone()
            current = int(row[0]) if row else 0
            for version, script in enumerate(MIGRATIONS[current:], start=current + 1):
                try:
                    await conn.executescript(script)
                    await conn.execute(f"PRAGMA user_version = {version:d}")
                    await conn.commit()
                except aiosqlite.Error as exc:
                    await conn.rollback()
                    raise MemoryError_(
                        f"Migration to schema v{version} failed: {exc}",
                        context={"path": str(self._path)},
                    ) from exc

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()
