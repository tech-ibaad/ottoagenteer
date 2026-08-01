"""Shared domain types.

These Pydantic models are the lingua franca between agents, integrations,
memory, and the TUI. Agents exchange them as structured outputs; the memory
layer persists them; the TUI renders them.
"""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return uuid.uuid4().hex


class OttoModel(BaseModel):
    """Base model: strict-ish, immutable-friendly defaults."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


# ---------------------------------------------------------------------------
# Leads
# ---------------------------------------------------------------------------


class LeadStatus(enum.StrEnum):
    NEW = "new"
    ENRICHING = "enriching"
    ENRICHED = "enriched"
    CONTACTED = "contacted"
    REPLIED = "replied"
    QUALIFIED = "qualified"
    DISQUALIFIED = "disqualified"


class Lead(OttoModel):
    id: str = Field(default_factory=new_id)
    full_name: str
    company: str | None = None
    title: str | None = None
    email: EmailStr | None = None
    linkedin_url: str | None = None
    twitter_handle: str | None = None
    website: str | None = None
    location: str | None = None
    source: str = Field(description="Where the lead was discovered (agent/tool name)")
    status: LeadStatus = LeadStatus.NEW
    enrichment: dict[str, Any] = Field(default_factory=dict)
    notes: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Outreach
# ---------------------------------------------------------------------------


class Channel(enum.StrEnum):
    EMAIL = "email"
    LINKEDIN = "linkedin"
    TWITTER = "twitter"


class MessageStatus(enum.StrEnum):
    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    SENT = "sent"
    FAILED = "failed"
    REJECTED = "rejected"


class OutreachMessage(OttoModel):
    id: str = Field(default_factory=new_id)
    lead_id: str
    campaign_id: str | None = None
    channel: Channel
    subject: str | None = None
    body: str
    status: MessageStatus = MessageStatus.DRAFT
    external_id: str | None = Field(default=None, description="Provider-side message id")
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    sent_at: datetime | None = None


class CampaignStatus(enum.StrEnum):
    PLANNING = "planning"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"


class Campaign(OttoModel):
    id: str = Field(default_factory=new_id)
    name: str
    objective: str
    channels: list[Channel] = Field(default_factory=list)
    status: CampaignStatus = CampaignStatus.PLANNING
    created_at: datetime = Field(default_factory=utcnow)


class CampaignStep(OttoModel):
    """One step of a campaign's sequence, e.g. "day 3, email, bump the thread"."""

    id: str = Field(default_factory=new_id)
    campaign_id: str
    step_number: int = Field(ge=1)
    channel: Channel
    delay_days: float = Field(
        default=0.0, ge=0, description="Wait after the previous step before this one is due"
    )
    instruction: str = Field(description="What the outreach agent should write for this step")
    stop_on_reply: bool = True


class EnrolmentState(enum.StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    REPLIED = "replied"
    STOPPED = "stopped"
    FAILED = "failed"


class Enrolment(OttoModel):
    """One lead's progress through one campaign."""

    id: str = Field(default_factory=new_id)
    campaign_id: str
    lead_id: str
    state: EnrolmentState = EnrolmentState.ACTIVE
    current_step: int = Field(default=0, description="Steps completed so far")
    due_at: datetime | None = Field(
        default=None, description="When the next step should run; None means immediately"
    )
    last_error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def is_due(self, *, now: datetime | None = None) -> bool:
        if self.state is not EnrolmentState.ACTIVE:
            return False
        if self.due_at is None:
            return True
        return (now or utcnow()) >= self.due_at


class SendRecord(OttoModel):
    """One completed outbound message, for rate limiting and auditing."""

    id: str = Field(default_factory=new_id)
    channel: str
    target: str
    domain: str | None = None
    message_id: str | None = None
    sent_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Video
# ---------------------------------------------------------------------------


class VideoKind(enum.StrEnum):
    AVATAR = "avatar"  # HeyGen avatar + voice
    FACELESS = "faceless"  # ElevenLabs audio only, no avatar
    MOTION_GRAPHICS = "motion_graphics"  # Remotion project rendered locally


class VideoStatus(enum.StrEnum):
    PLANNED = "planned"
    GENERATING_ASSETS = "generating_assets"
    RENDERING = "rendering"
    READY = "ready"
    UPLOADED = "uploaded"
    FAILED = "failed"


class VideoJob(OttoModel):
    id: str = Field(default_factory=new_id)
    kind: VideoKind
    title: str
    script: str = ""
    status: VideoStatus = VideoStatus.PLANNED
    assets: dict[str, str] = Field(
        default_factory=dict,
        description="Named asset paths/URLs (audio, video, thumbnail, project_dir)",
    )
    youtube_url: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Research
# ---------------------------------------------------------------------------


class ResearchFinding(OttoModel):
    id: str = Field(default_factory=new_id)
    topic: str
    summary: str
    sources: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Suppression list (do-not-contact)
# ---------------------------------------------------------------------------


class Suppression(OttoModel):
    """One do-not-contact entry. ``channel`` may be ``*`` for all channels."""

    target: str = Field(description="Lowercased email, @handle, or profile URL")
    channel: str = "*"
    reason: str = ""
    created_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Usage / spend accounting
# ---------------------------------------------------------------------------


class RunStatus(enum.StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class RunRecord(OttoModel):
    """One ``run_goal`` invocation and the model usage it consumed."""

    id: str = Field(default_factory=new_id)
    goal: str
    session_id: str = "default"
    status: RunStatus = RunStatus.RUNNING
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    error: str | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class SpendRecord(OttoModel):
    """One paid external action (HeyGen credits, ElevenLabs characters…)."""

    id: str = Field(default_factory=new_id)
    service: str
    action: str
    units: float
    unit: str = "unit"
    cost_usd: float | None = None
    created_at: datetime = Field(default_factory=utcnow)
    detail: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Task planning (ManagerAgent's ledger)
# ---------------------------------------------------------------------------


class TaskState(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class PlannedTask(OttoModel):
    id: str = Field(default_factory=new_id)
    description: str
    assignee: str = Field(description="Agent name responsible for the task")
    state: TaskState = TaskState.PENDING
    attempts: int = 0
    max_attempts: int = 3
    result: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Plan(OttoModel):
    id: str = Field(default_factory=new_id)
    goal: str
    tasks: list[PlannedTask] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)
