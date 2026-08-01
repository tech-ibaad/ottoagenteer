"""Typed repositories over the SQLite database.

Each store maps one domain type from :mod:`otto.core.types` to a table.
Full objects live in the ``data`` JSON column; frequently-queried fields
are mirrored into real columns for indexing.

Every write goes through :meth:`Database.transaction` so concurrent tasks
sharing the connection cannot interleave statements or commit each other's
partial state.
"""

from __future__ import annotations

import builtins
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from otto.core.approval import ApprovalRecord
from otto.core.errors import MemoryError_
from otto.core.types import (
    Campaign,
    CampaignStep,
    Channel,
    Enrolment,
    EnrolmentState,
    Lead,
    LeadStatus,
    MessageStatus,
    OutreachMessage,
    ResearchFinding,
    RunRecord,
    RunStatus,
    SendRecord,
    SpendRecord,
    Suppression,
    VideoJob,
    VideoStatus,
    utcnow,
)
from otto.memory.db import Database


class LeadStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, lead: Lead) -> Lead:
        lead.updated_at = datetime.now(UTC)
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO leads (id, status, email, company, data, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status, email=excluded.email, company=excluded.company,
                    data=excluded.data, updated_at=excluded.updated_at
                """,
                (
                    lead.id,
                    lead.status.value,
                    str(lead.email) if lead.email else None,
                    lead.company,
                    lead.model_dump_json(),
                    lead.created_at.isoformat(),
                    lead.updated_at.isoformat(),
                ),
            )
        return lead

    async def get(self, lead_id: str) -> Lead | None:
        cursor = await self._db.connection.execute(
            "SELECT data FROM leads WHERE id = ?", (lead_id,)
        )
        row = await cursor.fetchone()
        return Lead.model_validate_json(row["data"]) if row else None

    async def find_by_email(self, email: str) -> Lead | None:
        cursor = await self._db.connection.execute(
            "SELECT data FROM leads WHERE email = ?", (email,)
        )
        row = await cursor.fetchone()
        return Lead.model_validate_json(row["data"]) if row else None

    async def list(
        self, *, status: LeadStatus | None = None, limit: int = 100, offset: int = 0
    ) -> list[Lead]:
        if status is None:
            cursor = await self._db.connection.execute(
                "SELECT data FROM leads ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
        else:
            cursor = await self._db.connection.execute(
                "SELECT data FROM leads WHERE status = ? "
                "ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (status.value, limit, offset),
            )
        rows = await cursor.fetchall()
        return [Lead.model_validate_json(row["data"]) for row in rows]

    async def count(self) -> int:
        cursor = await self._db.connection.execute("SELECT COUNT(*) AS n FROM leads")
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0


class CampaignStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, campaign: Campaign) -> Campaign:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO campaigns (id, status, data, created_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET status=excluded.status, data=excluded.data
                """,
                (
                    campaign.id,
                    campaign.status.value,
                    campaign.model_dump_json(),
                    campaign.created_at.isoformat(),
                ),
            )
        return campaign

    async def get(self, campaign_id: str) -> Campaign | None:
        cursor = await self._db.connection.execute(
            "SELECT data FROM campaigns WHERE id = ?", (campaign_id,)
        )
        row = await cursor.fetchone()
        return Campaign.model_validate_json(row["data"]) if row else None

    async def list(self, *, limit: int = 100) -> list[Campaign]:
        cursor = await self._db.connection.execute(
            "SELECT data FROM campaigns ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [Campaign.model_validate_json(row["data"]) for row in rows]


class CampaignStepStore:
    """The ordered sequence a campaign runs for each enrolled lead."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def replace_all(self, campaign_id: str, steps: list[CampaignStep]) -> list[CampaignStep]:
        """Set a campaign's sequence atomically (steps are rewritten, not merged)."""
        async with self._db.transaction() as conn:
            await conn.execute(
                "DELETE FROM campaign_steps WHERE campaign_id = ?", (campaign_id,)
            )
            for step in steps:
                await conn.execute(
                    """
                    INSERT INTO campaign_steps
                        (id, campaign_id, step_number, channel, delay_days,
                         instruction, stop_on_reply)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        step.id,
                        campaign_id,
                        step.step_number,
                        step.channel.value,
                        step.delay_days,
                        step.instruction,
                        int(step.stop_on_reply),
                    ),
                )
        return steps

    async def list_for(self, campaign_id: str) -> list[CampaignStep]:
        cursor = await self._db.connection.execute(
            "SELECT * FROM campaign_steps WHERE campaign_id = ? ORDER BY step_number",
            (campaign_id,),
        )
        return [self._row(row) for row in await cursor.fetchall()]

    async def get(self, campaign_id: str, step_number: int) -> CampaignStep | None:
        cursor = await self._db.connection.execute(
            "SELECT * FROM campaign_steps WHERE campaign_id = ? AND step_number = ?",
            (campaign_id, step_number),
        )
        row = await cursor.fetchone()
        return self._row(row) if row else None

    @staticmethod
    def _row(row: aiosqlite.Row) -> CampaignStep:
        return CampaignStep(
            id=str(row["id"]),
            campaign_id=str(row["campaign_id"]),
            step_number=int(row["step_number"]),
            channel=Channel(str(row["channel"])),
            delay_days=float(row["delay_days"]),
            instruction=str(row["instruction"]),
            stop_on_reply=bool(row["stop_on_reply"]),
        )


class EnrolmentStore:
    """Which leads are in which campaign, and what is due next."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, enrolment: Enrolment) -> Enrolment:
        enrolment.updated_at = utcnow()
        try:
            async with self._db.transaction() as conn:
                await conn.execute(
                    """
                    INSERT INTO enrolments (id, campaign_id, lead_id, state, current_step,
                                            due_at, last_error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(campaign_id, lead_id) DO UPDATE SET
                        state=excluded.state, current_step=excluded.current_step,
                        due_at=excluded.due_at, last_error=excluded.last_error,
                        updated_at=excluded.updated_at
                    """,
                    (
                        enrolment.id,
                        enrolment.campaign_id,
                        enrolment.lead_id,
                        enrolment.state.value,
                        enrolment.current_step,
                        enrolment.due_at.isoformat() if enrolment.due_at else None,
                        enrolment.last_error,
                        enrolment.created_at.isoformat(),
                        enrolment.updated_at.isoformat(),
                    ),
                )
        except aiosqlite.IntegrityError as exc:
            raise MemoryError_(
                f"Cannot enrol lead {enrolment.lead_id!r} in campaign "
                f"{enrolment.campaign_id!r}: one of them does not exist",
                context={"error": str(exc)},
            ) from exc
        return enrolment

    async def get(self, campaign_id: str, lead_id: str) -> Enrolment | None:
        cursor = await self._db.connection.execute(
            "SELECT * FROM enrolments WHERE campaign_id = ? AND lead_id = ?",
            (campaign_id, lead_id),
        )
        row = await cursor.fetchone()
        return self._row(row) if row else None

    async def list_for_campaign(self, campaign_id: str, *, limit: int = 500) -> list[Enrolment]:
        cursor = await self._db.connection.execute(
            "SELECT * FROM enrolments WHERE campaign_id = ? ORDER BY created_at LIMIT ?",
            (campaign_id, limit),
        )
        return [self._row(row) for row in await cursor.fetchall()]

    async def due(self, *, now: datetime | None = None, limit: int = 50) -> list[Enrolment]:
        """Active enrolments whose next step is ready to run, oldest first."""
        moment = (now or utcnow()).isoformat()
        cursor = await self._db.connection.execute(
            "SELECT * FROM enrolments WHERE state = ? AND (due_at IS NULL OR due_at <= ?) "
            "ORDER BY COALESCE(due_at, created_at) LIMIT ?",
            (EnrolmentState.ACTIVE.value, moment, limit),
        )
        return [self._row(row) for row in await cursor.fetchall()]

    async def counts_by_state(self, campaign_id: str) -> dict[str, int]:
        cursor = await self._db.connection.execute(
            "SELECT state, COUNT(*) AS n FROM enrolments WHERE campaign_id = ? GROUP BY state",
            (campaign_id,),
        )
        return {str(row["state"]): int(row["n"]) for row in await cursor.fetchall()}

    @staticmethod
    def _row(row: aiosqlite.Row) -> Enrolment:
        due = row["due_at"]
        return Enrolment(
            id=str(row["id"]),
            campaign_id=str(row["campaign_id"]),
            lead_id=str(row["lead_id"]),
            state=EnrolmentState(str(row["state"])),
            current_step=int(row["current_step"]),
            due_at=datetime.fromisoformat(str(due)) if due else None,
            last_error=str(row["last_error"]) if row["last_error"] else None,
            created_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
        )


class SendStore:
    """Append-only log of what actually went out; the rate limiter counts it."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, record: SendRecord) -> SendRecord:
        async with self._db.transaction() as conn:
            await conn.execute(
                "INSERT INTO sends (id, channel, target, domain, message_id, sent_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.channel,
                    record.target,
                    record.domain,
                    record.message_id,
                    record.sent_at.isoformat(),
                ),
            )
        return record

    async def count_since(self, channel: str, *, since: datetime) -> int:
        cursor = await self._db.connection.execute(
            "SELECT COUNT(*) AS n FROM sends WHERE channel = ? AND sent_at >= ?",
            (channel, since.isoformat()),
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def count_domain_since(self, domain: str, *, since: datetime) -> int:
        cursor = await self._db.connection.execute(
            "SELECT COUNT(*) AS n FROM sends WHERE domain = ? AND sent_at >= ?",
            (domain, since.isoformat()),
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def last_sent_at(self, channel: str) -> datetime | None:
        cursor = await self._db.connection.execute(
            "SELECT MAX(sent_at) AS last FROM sends WHERE channel = ?", (channel,)
        )
        row = await cursor.fetchone()
        return datetime.fromisoformat(str(row["last"])) if row and row["last"] else None

    async def recent(self, *, limit: int = 100) -> list[SendRecord]:
        cursor = await self._db.connection.execute(
            "SELECT * FROM sends ORDER BY sent_at DESC LIMIT ?", (limit,)
        )
        return [
            SendRecord(
                id=str(row["id"]),
                channel=str(row["channel"]),
                target=str(row["target"]),
                domain=str(row["domain"]) if row["domain"] else None,
                message_id=str(row["message_id"]) if row["message_id"] else None,
                sent_at=datetime.fromisoformat(str(row["sent_at"])),
            )
            for row in await cursor.fetchall()
        ]


class MessageStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, message: OutreachMessage) -> OutreachMessage:
        try:
            async with self._db.transaction() as conn:
                await conn.execute(
                    """
                    INSERT INTO messages
                        (id, lead_id, campaign_id, channel, status, data, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        status=excluded.status, data=excluded.data
                    """,
                    (
                        message.id,
                        message.lead_id,
                        message.campaign_id,
                        message.channel.value,
                        message.status.value,
                        message.model_dump_json(),
                        message.created_at.isoformat(),
                    ),
                )
        except aiosqlite.IntegrityError as exc:
            raise MemoryError_(
                f"Cannot save message {message.id}: lead {message.lead_id!r} does not exist",
                context={"error": str(exc)},
            ) from exc
        return message

    async def get(self, message_id: str) -> OutreachMessage | None:
        cursor = await self._db.connection.execute(
            "SELECT data FROM messages WHERE id = ?", (message_id,)
        )
        row = await cursor.fetchone()
        return OutreachMessage.model_validate_json(row["data"]) if row else None

    async def list_for_lead(self, lead_id: str) -> list[OutreachMessage]:
        cursor = await self._db.connection.execute(
            "SELECT data FROM messages WHERE lead_id = ? ORDER BY created_at", (lead_id,)
        )
        rows = await cursor.fetchall()
        return [OutreachMessage.model_validate_json(row["data"]) for row in rows]

    async def list_by_status(
        self, status: MessageStatus, *, limit: int = 100
    ) -> list[OutreachMessage]:
        cursor = await self._db.connection.execute(
            "SELECT data FROM messages WHERE status = ? ORDER BY created_at DESC LIMIT ?",
            (status.value, limit),
        )
        rows = await cursor.fetchall()
        return [OutreachMessage.model_validate_json(row["data"]) for row in rows]

    async def list(self, *, limit: int = 100) -> list[OutreachMessage]:
        cursor = await self._db.connection.execute(
            "SELECT data FROM messages ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [OutreachMessage.model_validate_json(row["data"]) for row in rows]


class VideoStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, job: VideoJob) -> VideoJob:
        job.updated_at = datetime.now(UTC)
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO video_jobs (id, kind, status, data, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind, status=excluded.status,
                    data=excluded.data, updated_at=excluded.updated_at
                """,
                (
                    job.id,
                    job.kind.value,
                    job.status.value,
                    job.model_dump_json(),
                    job.created_at.isoformat(),
                    job.updated_at.isoformat(),
                ),
            )
        return job

    async def get(self, job_id: str) -> VideoJob | None:
        cursor = await self._db.connection.execute(
            "SELECT data FROM video_jobs WHERE id = ?", (job_id,)
        )
        row = await cursor.fetchone()
        return VideoJob.model_validate_json(row["data"]) if row else None

    async def list(self, *, status: VideoStatus | None = None, limit: int = 100) -> list[VideoJob]:
        if status is None:
            cursor = await self._db.connection.execute(
                "SELECT data FROM video_jobs ORDER BY updated_at DESC LIMIT ?", (limit,)
            )
        else:
            cursor = await self._db.connection.execute(
                "SELECT data FROM video_jobs WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                (status.value, limit),
            )
        rows = await cursor.fetchall()
        return [VideoJob.model_validate_json(row["data"]) for row in rows]


class ResearchStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, finding: ResearchFinding) -> ResearchFinding:
        async with self._db.transaction() as conn:
            await conn.execute(
                "INSERT INTO research_findings (id, topic, data, created_at) VALUES (?, ?, ?, ?)",
                (
                    finding.id,
                    finding.topic,
                    finding.model_dump_json(),
                    finding.created_at.isoformat(),
                ),
            )
        return finding

    async def search(self, topic_substring: str, *, limit: int = 20) -> list[ResearchFinding]:
        cursor = await self._db.connection.execute(
            "SELECT data FROM research_findings WHERE topic LIKE ? "
            "ORDER BY created_at DESC LIMIT ?",
            (f"%{topic_substring}%", limit),
        )
        rows = await cursor.fetchall()
        return [ResearchFinding.model_validate_json(row["data"]) for row in rows]

    async def list(self, *, limit: int = 100) -> list[ResearchFinding]:
        cursor = await self._db.connection.execute(
            "SELECT data FROM research_findings ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [ResearchFinding.model_validate_json(row["data"]) for row in rows]


@dataclass(slots=True, frozen=True)
class ApprovalAuditEntry:
    """One persisted approval decision, as read back from the audit table."""

    id: str
    action: str
    decision: str
    requested_by: str
    summary: str
    detail: dict[str, Any]
    reason: str
    edited: bool
    resolved_at: datetime


class ApprovalAuditStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, record: ApprovalRecord) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO approval_audit (id, action, decision, requested_by, data, resolved_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.request.id,
                    record.request.action,
                    record.decision.value,
                    record.request.requested_by,
                    json.dumps(
                        {
                            "summary": record.request.summary,
                            "detail": record.request.detail,
                            "reason": record.reason,
                            "edits": record.edits,
                        },
                        default=str,
                    ),
                    record.resolved_at.isoformat(),
                ),
            )

    async def list(self, *, limit: int = 100) -> list[ApprovalAuditEntry]:
        """Most recent decisions first — survives restarts, unlike the in-memory log."""
        cursor = await self._db.connection.execute(
            "SELECT id, action, decision, requested_by, data, resolved_at "
            "FROM approval_audit ORDER BY resolved_at DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        entries: list[ApprovalAuditEntry] = []
        for row in rows:
            try:
                payload = json.loads(row["data"])
            except ValueError:
                payload = {}
            entries.append(
                ApprovalAuditEntry(
                    id=str(row["id"]),
                    action=str(row["action"]),
                    decision=str(row["decision"]),
                    requested_by=str(row["requested_by"]),
                    summary=str(payload.get("summary", "")),
                    detail=payload.get("detail") or {},
                    reason=str(payload.get("reason", "")),
                    edited=bool(payload.get("edits")),
                    resolved_at=datetime.fromisoformat(str(row["resolved_at"])),
                )
            )
        return entries

    async def count(self) -> int:
        cursor = await self._db.connection.execute("SELECT COUNT(*) AS n FROM approval_audit")
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0


class SuppressionStore:
    """Do-not-contact list, checked before every outbound message."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def normalise(target: str) -> str:
        return target.strip().lower()

    async def add(self, suppression: Suppression) -> Suppression:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO suppressions (target, channel, reason, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(target, channel) DO UPDATE SET reason=excluded.reason
                """,
                (
                    self.normalise(suppression.target),
                    suppression.channel,
                    suppression.reason,
                    suppression.created_at.isoformat(),
                ),
            )
        return suppression

    async def remove(self, target: str, channel: str = "*") -> bool:
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "DELETE FROM suppressions WHERE target = ? AND channel = ?",
                (self.normalise(target), channel),
            )
        return cursor.rowcount > 0

    async def find(self, target: str, channel: str) -> Suppression | None:
        """Return the matching entry (channel-specific or wildcard), if any."""
        cursor = await self._db.connection.execute(
            "SELECT target, channel, reason, created_at FROM suppressions "
            "WHERE target = ? AND channel IN (?, '*') ORDER BY channel = '*' LIMIT 1",
            (self.normalise(target), channel),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return Suppression(
            target=str(row["target"]),
            channel=str(row["channel"]),
            reason=str(row["reason"]),
            created_at=datetime.fromisoformat(str(row["created_at"])),
        )

    async def list(self, *, limit: int = 200) -> list[Suppression]:
        cursor = await self._db.connection.execute(
            "SELECT target, channel, reason, created_at FROM suppressions "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        return [
            Suppression(
                target=str(row["target"]),
                channel=str(row["channel"]),
                reason=str(row["reason"]),
                created_at=datetime.fromisoformat(str(row["created_at"])),
            )
            for row in rows
        ]


class RunStore:
    """Per-goal run ledger with model usage and cost."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, run: RunRecord) -> RunRecord:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO runs (id, goal, session_id, status, started_at, finished_at,
                                  requests, input_tokens, output_tokens, cost_usd, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status, finished_at=excluded.finished_at,
                    requests=excluded.requests, input_tokens=excluded.input_tokens,
                    output_tokens=excluded.output_tokens, cost_usd=excluded.cost_usd,
                    error=excluded.error
                """,
                (
                    run.id,
                    run.goal,
                    run.session_id,
                    run.status.value,
                    run.started_at.isoformat(),
                    run.finished_at.isoformat() if run.finished_at else None,
                    run.requests,
                    run.input_tokens,
                    run.output_tokens,
                    run.cost_usd,
                    run.error,
                ),
            )
        return run

    async def list(self, *, limit: int = 50) -> list[RunRecord]:
        cursor = await self._db.connection.execute(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_run(row) for row in rows]

    async def cost_since(self, since: datetime) -> float:
        """Estimated spend since a moment — the daily budget reads this."""
        cursor = await self._db.connection.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS cost FROM runs WHERE started_at >= ?",
            (since.isoformat(),),
        )
        row = await cursor.fetchone()
        return float(row["cost"]) if row else 0.0

    async def stale_running(self, *, older_than: datetime) -> builtins.list[RunRecord]:
        """Runs still marked RUNNING from a previous process — i.e. crashed."""
        cursor = await self._db.connection.execute(
            "SELECT * FROM runs WHERE status = ? AND started_at < ?",
            (RunStatus.RUNNING.value, older_than.isoformat()),
        )
        return [self._row_to_run(row) for row in await cursor.fetchall()]

    async def totals(self) -> dict[str, float]:
        cursor = await self._db.connection.execute(
            "SELECT COUNT(*) AS runs, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
            "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
            "COALESCE(SUM(cost_usd), 0) AS cost_usd FROM runs"
        )
        row = await cursor.fetchone()
        if row is None:
            return {"runs": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        return {
            "runs": float(row["runs"]),
            "input_tokens": float(row["input_tokens"]),
            "output_tokens": float(row["output_tokens"]),
            "cost_usd": float(row["cost_usd"]),
        }

    @staticmethod
    def _row_to_run(row: aiosqlite.Row) -> RunRecord:
        finished = row["finished_at"]
        return RunRecord(
            id=str(row["id"]),
            goal=str(row["goal"]),
            session_id=str(row["session_id"]),
            status=RunStatus(str(row["status"])),
            started_at=datetime.fromisoformat(str(row["started_at"])),
            finished_at=datetime.fromisoformat(str(finished)) if finished else None,
            requests=int(row["requests"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            cost_usd=float(row["cost_usd"]) if row["cost_usd"] is not None else None,
            error=str(row["error"]) if row["error"] else None,
        )


class SpendStore:
    """Ledger of paid external actions (HeyGen credits, ElevenLabs characters…)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, record: SpendRecord) -> SpendRecord:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO spend (id, service, action, units, unit, cost_usd, created_at, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.service,
                    record.action,
                    record.units,
                    record.unit,
                    record.cost_usd,
                    record.created_at.isoformat(),
                    json.dumps(record.detail, default=str),
                ),
            )
        return record

    async def list(self, *, limit: int = 100) -> list[SpendRecord]:
        cursor = await self._db.connection.execute(
            "SELECT * FROM spend ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        records: list[SpendRecord] = []
        for row in rows:
            try:
                detail = json.loads(row["detail"])
            except ValueError:
                detail = {}
            records.append(
                SpendRecord(
                    id=str(row["id"]),
                    service=str(row["service"]),
                    action=str(row["action"]),
                    units=float(row["units"]),
                    unit=str(row["unit"]),
                    cost_usd=float(row["cost_usd"]) if row["cost_usd"] is not None else None,
                    created_at=datetime.fromisoformat(str(row["created_at"])),
                    detail=detail if isinstance(detail, dict) else {},
                )
            )
        return records

    async def totals_by_service(self) -> dict[str, float]:
        cursor = await self._db.connection.execute(
            "SELECT service, COALESCE(SUM(units), 0) AS units FROM spend GROUP BY service"
        )
        rows = await cursor.fetchall()
        return {str(row["service"]): float(row["units"]) for row in rows}


class KVStore:
    """Small string key/value store for runtime state (session ids, caches)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, key: str) -> str | None:
        cursor = await self._db.connection.execute("SELECT value FROM kv WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return str(row["value"]) if row else None

    async def set(self, key: str, value: str) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    async def delete(self, key: str) -> None:
        async with self._db.transaction() as conn:
            await conn.execute("DELETE FROM kv WHERE key = ?", (key,))


class RetentionSweeper:
    """Applies the data-retention policy.

    Approval audit rows are never swept: they are the record of what a human
    authorised, and are the last thing anyone should thin out.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def purge(
        self,
        *,
        lead_days: int | None = None,
        message_days: int | None = None,
        research_days: int | None = None,
        run_days: int | None = None,
    ) -> dict[str, int]:
        """Delete data past its retention window; returns per-table counts."""
        deleted: dict[str, int] = {}
        now = utcnow()

        if message_days is not None:
            deleted["messages"] = await self._delete(
                "DELETE FROM messages WHERE created_at < ?", now - timedelta(days=message_days)
            )
        if lead_days is not None:
            # Only leads we never contacted: a contacted lead's history is
            # bound up with messages and the audit trail.
            deleted["leads"] = await self._delete(
                "DELETE FROM leads WHERE updated_at < ? AND status = 'new' "
                "AND id NOT IN (SELECT lead_id FROM messages)",
                now - timedelta(days=lead_days),
            )
        if research_days is not None:
            deleted["research_findings"] = await self._delete(
                "DELETE FROM research_findings WHERE created_at < ?",
                now - timedelta(days=research_days),
            )
        if run_days is not None:
            deleted["runs"] = await self._delete(
                "DELETE FROM runs WHERE started_at < ?", now - timedelta(days=run_days)
            )
            deleted["sends"] = await self._delete(
                "DELETE FROM sends WHERE sent_at < ?", now - timedelta(days=run_days)
            )
        return {table: count for table, count in deleted.items() if count}

    async def forget_lead(self, lead_id: str) -> dict[str, int]:
        """Erase one person: their lead row and every message to them.

        This is the data-subject deletion path. The approval audit keeps its
        record that a decision was made, but the personal payload goes.
        """
        removed: dict[str, int] = {}
        async with self._db.transaction() as conn:
            cursor = await conn.execute("DELETE FROM messages WHERE lead_id = ?", (lead_id,))
            removed["messages"] = cursor.rowcount
            cursor = await conn.execute("DELETE FROM enrolments WHERE lead_id = ?", (lead_id,))
            removed["enrolments"] = cursor.rowcount
            cursor = await conn.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
            removed["leads"] = cursor.rowcount
        return removed

    async def _delete(self, sql: str, cutoff: datetime) -> int:
        async with self._db.transaction() as conn:
            cursor = await conn.execute(sql, (cutoff.isoformat(),))
            return int(cursor.rowcount)


class MemoryStores:
    """Aggregates all repositories over one database connection."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.leads = LeadStore(db)
        self.campaigns = CampaignStore(db)
        self.steps = CampaignStepStore(db)
        self.enrolments = EnrolmentStore(db)
        self.sends = SendStore(db)
        self.retention = RetentionSweeper(db)
        self.messages = MessageStore(db)
        self.videos = VideoStore(db)
        self.research = ResearchStore(db)
        self.approvals = ApprovalAuditStore(db)
        self.suppressions = SuppressionStore(db)
        self.runs = RunStore(db)
        self.spend = SpendStore(db)
        self.kv = KVStore(db)
