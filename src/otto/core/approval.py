"""Human-in-the-loop approval gate.

Any tool that performs an *external* action (send an email, post to
LinkedIn/X, upload to YouTube, spend HeyGen/ElevenLabs credits) must pass
through :class:`ApprovalGate` first. The gate publishes an
``APPROVAL_REQUESTED`` event, then suspends the calling coroutine until the
human resolves it in the TUI (or the policy auto-resolves it).

Policies:

* ``ALWAYS_ASK``  – every external action requires an explicit decision.
* ``AUTO_APPROVE`` – headless/CI mode; approves and records the decision.
* ``DENY_ALL``    – dry-run mode; every external action is rejected.

Under ``ALWAYS_ASK`` two narrower escape hatches exist, both recorded in the
audit log like any other decision:

* **Rules** — ``settings.approval.auto_approve_actions`` holds fnmatch
  patterns (e.g. ``elevenlabs.*``) that are approved without asking.
* **Session trust** — the reviewer can approve every remaining action of one
  kind for the life of the process via :meth:`trust_action`.

Callers must act on :attr:`ApprovalRecord.approved_payload` rather than
rebuilding provider arguments after the decision, so that what the human
reviewed is provably what gets sent.
"""

from __future__ import annotations

import asyncio
import enum
import fnmatch
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog

from otto.core.errors import ApprovalDeniedError, ApprovalTimeoutError
from otto.core.events import EventBus, EventKind
from otto.core.types import new_id

logger = structlog.get_logger("otto.approval")


class ApprovalPolicy(enum.StrEnum):
    ALWAYS_ASK = "always_ask"
    AUTO_APPROVE = "auto_approve"
    DENY_ALL = "deny_all"


class ApprovalDecision(enum.StrEnum):
    APPROVED = "approved"
    DENIED = "denied"
    TIMED_OUT = "timed_out"


@dataclass(slots=True)
class ApprovalRequest:
    """A pending request for human sign-off on one external action."""

    action: str  # e.g. "email.send", "youtube.upload"
    summary: str  # one-line human-readable description
    detail: dict[str, Any]  # full payload for the reviewer to inspect
    requested_by: str  # agent name
    #: The exact provider-side arguments the caller will send if approved.
    #: Callers MUST perform the action with :attr:`ApprovalRecord.approved_payload`
    #: rather than rebuilding arguments after the decision, so that what was
    #: reviewed is provably what is sent. Defaults to ``detail``.
    payload: dict[str, Any] | None = None
    id: str = field(default_factory=new_id)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    #: Keys of :attr:`payload` the reviewer may rewrite before approving
    #: (e.g. an email subject/body). Empty means the payload is read-only.
    editable_fields: tuple[str, ...] = ()

    def effective_payload(self) -> dict[str, Any]:
        return self.payload if self.payload is not None else self.detail


@dataclass(slots=True)
class ApprovalRecord:
    request: ApprovalRequest
    decision: ApprovalDecision
    reason: str = ""
    resolved_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    #: Reviewer edits applied to the payload before approval, if any.
    edits: dict[str, Any] = field(default_factory=dict)

    @property
    def approved_payload(self) -> dict[str, Any]:
        """The exact arguments that were approved — use these to act."""
        return {**self.request.effective_payload(), **self.edits}

    @property
    def was_edited(self) -> bool:
        return bool(self.edits)


@dataclass(slots=True)
class _Resolution:
    decision: ApprovalDecision
    reason: str = ""
    edits: dict[str, Any] = field(default_factory=dict)


class ApprovalGate:
    """Suspends external actions until a human (or policy) decides."""

    def __init__(
        self,
        bus: EventBus,
        *,
        policy: ApprovalPolicy = ApprovalPolicy.ALWAYS_ASK,
        timeout_seconds: float | None = None,
        auto_approve_actions: Iterable[str] = (),
        on_record: Callable[[ApprovalRecord], Awaitable[None]] | None = None,
    ) -> None:
        self._bus = bus
        self.policy = policy
        self._timeout = timeout_seconds
        self._rules = tuple(auto_approve_actions)
        self._on_record = on_record
        self._pending: dict[str, asyncio.Future[_Resolution]] = {}
        self._requests: dict[str, ApprovalRequest] = {}
        self._trusted: set[str] = set()
        self.audit_log: list[ApprovalRecord] = []

    @property
    def pending_ids(self) -> list[str]:
        return list(self._pending)

    @property
    def pending_requests(self) -> list[ApprovalRequest]:
        """Requests still awaiting a decision, oldest first."""
        return [self._requests[rid] for rid in self._pending if rid in self._requests]

    @property
    def trusted_actions(self) -> list[str]:
        return sorted(self._trusted)

    def trust_action(self, action: str) -> None:
        """Auto-approve every further request for ``action`` this session."""
        self._trusted.add(action)
        logger.info("approval_action_trusted", action=action)

    def untrust_action(self, action: str) -> None:
        self._trusted.discard(action)

    def _auto_reason(self, action: str) -> str | None:
        """Why ``action`` may skip the human, or None if it may not."""
        if action in self._trusted:
            return "auto-approved: trusted for this session"
        for pattern in self._rules:
            if fnmatch.fnmatch(action, pattern):
                return f"auto-approved by rule {pattern!r}"
        return None

    async def require(
        self,
        *,
        action: str,
        summary: str,
        detail: dict[str, Any],
        requested_by: str,
        payload: dict[str, Any] | None = None,
        editable_fields: Iterable[str] = (),
    ) -> ApprovalRecord:
        """Block until the action is approved; raise if it is not.

        Args:
            action: Stable dotted action id, e.g. ``email.send``.
            summary: One line for the reviewer.
            detail: Human-readable payload shown in the approval modal.
            requested_by: Agent name, for the audit trail.
            payload: The exact provider arguments to use if approved. Read it
                back from :attr:`ApprovalRecord.approved_payload`; defaults to
                ``detail`` when omitted.
            editable_fields: Payload keys the reviewer may rewrite.

        Raises:
            ApprovalDeniedError: the reviewer (or DENY_ALL policy) rejected it.
            ApprovalTimeoutError: no decision within ``timeout_seconds``.
        """
        request = ApprovalRequest(
            action=action,
            summary=summary,
            detail=detail,
            requested_by=requested_by,
            payload=payload,
            editable_fields=tuple(editable_fields),
        )

        if self.policy is ApprovalPolicy.DENY_ALL:
            await self._record(request, ApprovalDecision.DENIED, "denied by dry-run policy")
            raise ApprovalDeniedError(
                f"Action {action!r} denied by dry-run policy", context={"request_id": request.id}
            )
        if self.policy is ApprovalPolicy.AUTO_APPROVE:
            return await self._record(
                request, ApprovalDecision.APPROVED, "auto-approved by policy"
            )
        auto_reason = self._auto_reason(action)
        if auto_reason is not None:
            return await self._record(request, ApprovalDecision.APPROVED, auto_reason)

        future: asyncio.Future[_Resolution] = asyncio.get_running_loop().create_future()
        self._pending[request.id] = future
        self._requests[request.id] = request
        self._bus.emit(
            EventKind.APPROVAL_REQUESTED,
            requested_by,
            request_id=request.id,
            action=action,
            summary=summary,
            detail=detail,
            editable_fields=list(request.editable_fields),
        )
        try:
            resolution = await asyncio.wait_for(future, timeout=self._timeout)
        except TimeoutError:
            await self._record(request, ApprovalDecision.TIMED_OUT, "no decision before timeout")
            raise ApprovalTimeoutError(
                f"Approval for {action!r} timed out after {self._timeout:.0f}s",
                context={"request_id": request.id},
            ) from None
        finally:
            self._pending.pop(request.id, None)
            self._requests.pop(request.id, None)

        record = await self._record(
            request, resolution.decision, resolution.reason, edits=resolution.edits
        )
        if resolution.decision is not ApprovalDecision.APPROVED:
            raise ApprovalDeniedError(
                f"Action {action!r} denied by reviewer: {resolution.reason or 'no reason given'}",
                context={"request_id": request.id},
            )
        return record

    def resolve(
        self,
        request_id: str,
        decision: ApprovalDecision,
        reason: str = "",
        edits: dict[str, Any] | None = None,
    ) -> bool:
        """Called by the TUI (or tests) to resolve a pending request.

        ``edits`` may rewrite payload keys the request marked editable;
        anything else is ignored. Returns False if the request is unknown or
        already resolved.
        """
        future = self._pending.get(request_id)
        if future is None or future.done():
            logger.warning(
                "approval_resolve_ignored",
                request_id=request_id,
                reason="unknown or already resolved",
            )
            return False
        request = self._requests.get(request_id)
        allowed: dict[str, Any] = {}
        if edits and request is not None:
            allowed = {k: v for k, v in edits.items() if k in request.editable_fields}
            rejected = sorted(set(edits) - set(allowed))
            if rejected:
                logger.warning(
                    "approval_edits_rejected", request_id=request_id, fields=rejected
                )
        future.set_result(_Resolution(decision=decision, reason=reason, edits=allowed))
        return True

    def cancel_pending(self, reason: str = "Otto is shutting down") -> int:
        """Deny every pending request so no tool coroutine hangs forever.

        Returns the number of requests cancelled. Called on shutdown: a
        pending approval whose reviewer has gone away must fail closed.
        """
        cancelled = 0
        for request_id, future in list(self._pending.items()):
            if future.done():
                continue
            future.set_result(_Resolution(decision=ApprovalDecision.DENIED, reason=reason))
            cancelled += 1
            logger.warning("approval_cancelled", request_id=request_id, reason=reason)
        return cancelled

    async def _record(
        self,
        request: ApprovalRequest,
        decision: ApprovalDecision,
        reason: str,
        edits: dict[str, Any] | None = None,
    ) -> ApprovalRecord:
        record = ApprovalRecord(
            request=request, decision=decision, reason=reason, edits=edits or {}
        )
        self.audit_log.append(record)
        if self._on_record is not None:
            try:
                await self._on_record(record)
            except Exception:  # noqa: BLE001 — audit persistence must not block decisions
                logger.exception("approval_audit_persist_failed", request_id=request.id)
        self._bus.emit(
            EventKind.APPROVAL_RESOLVED,
            request.requested_by,
            request_id=request.id,
            action=request.action,
            decision=decision.value,
            reason=reason,
            edited=record.was_edited,
        )
        return record
