"""Tests for the Runtime's own responsibilities: usage accounting, health,
and shutdown. Agents and integrations are faked — nothing here talks to a
model or the network.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from otto.core.approval import ApprovalGate, ApprovalPolicy
from otto.core.errors import ApprovalDeniedError
from otto.core.events import EventBus
from otto.core.types import RunStatus
from otto.integrations.base import Integration
from otto.memory.store import MemoryStores
from otto.plugins.registry import PluginRegistry
from otto.runtime import Runtime


class FakeUsage:
    def __init__(self) -> None:
        self.requests = 3
        self.input_tokens = 1_200
        self.output_tokens = 400


class FakeResult:
    """Shaped like the SDK's streamed result, as far as Runtime cares."""

    def __init__(self, output: str = "done") -> None:
        self.final_output = output
        self.context_wrapper = type("Ctx", (), {"usage": FakeUsage()})()


class FlakyIntegration(Integration):
    name = "flaky"

    def __init__(self, *, healthy: bool = True, raises: bool = False) -> None:
        self.healthy = healthy
        self.raises = raises
        self.closed = False

    async def start(self) -> None:
        pass

    async def aclose(self) -> None:
        self.closed = True
        if self.raises:
            raise RuntimeError("close blew up")

    async def health_check(self) -> bool:
        if self.raises:
            raise RuntimeError("probe blew up")
        return self.healthy


def _runtime(settings: Any, db: Any) -> Runtime:
    bus = EventBus()
    stores = MemoryStores(db)

    async def persist(record: Any) -> None:
        await stores.approvals.add(record)

    return Runtime(
        settings,
        bus=bus,
        db=db,
        stores=stores,
        approval=ApprovalGate(bus, policy=ApprovalPolicy.AUTO_APPROVE, on_record=persist),
        registry=PluginRegistry(),
    )


# -- usage accounting ---------------------------------------------------------


async def test_run_goal_records_usage(settings, db, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _runtime(settings, db)
    monkeypatch.setattr(runtime, "agent", lambda name: object())
    monkeypatch.setattr(runtime, "open_session", lambda session_id="default": None)

    async def fake_run(*args: Any, **kwargs: Any) -> FakeResult:
        return FakeResult("all done")

    monkeypatch.setattr("otto.runtime.run_streamed_to_bus", fake_run)

    answer = await runtime.run_goal("find leads", session_id="s1")

    assert answer == "all done"
    (record,) = await runtime.stores.runs.list()
    assert record.status is RunStatus.COMPLETED
    assert record.goal == "find leads"
    assert record.session_id == "s1"
    assert (record.input_tokens, record.output_tokens, record.requests) == (1200, 400, 3)
    assert record.finished_at is not None
    assert record.cost_usd is None  # unpriced by default


async def test_run_goal_records_a_failure(settings, db, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _runtime(settings, db)
    monkeypatch.setattr(runtime, "agent", lambda name: object())
    monkeypatch.setattr(runtime, "open_session", lambda session_id="default": None)

    async def boom(*args: Any, **kwargs: Any) -> FakeResult:
        raise RuntimeError("model exploded")

    monkeypatch.setattr("otto.runtime.run_streamed_to_bus", boom)

    with pytest.raises(RuntimeError, match="model exploded"):
        await runtime.run_goal("find leads")

    (record,) = await runtime.stores.runs.list()
    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert "model exploded" in record.error


async def test_run_goal_costs_when_prices_are_configured(
    clean_env, monkeypatch: pytest.MonkeyPatch, tmp_path, db
) -> None:
    from otto.config.settings import Settings

    monkeypatch.setenv("OTTO_OPENAI__PRICE_INPUT_PER_MTOK", "1")
    monkeypatch.setenv("OTTO_OPENAI__PRICE_OUTPUT_PER_MTOK", "10")
    runtime = _runtime(Settings(data_dir=tmp_path), db)
    monkeypatch.setattr(runtime, "agent", lambda name: object())
    monkeypatch.setattr(runtime, "open_session", lambda session_id="default": None)

    async def fake_run(*args: Any, **kwargs: Any) -> FakeResult:
        return FakeResult()

    monkeypatch.setattr("otto.runtime.run_streamed_to_bus", fake_run)
    await runtime.run_goal("x")

    (record,) = await runtime.stores.runs.list()
    # 1200 in @ $1/Mtok + 400 out @ $10/Mtok
    assert record.cost_usd == pytest.approx(0.0012 + 0.004)


# -- health -------------------------------------------------------------------


async def test_health_reports_every_subsystem(settings, db) -> None:
    runtime = _runtime(settings, db)
    runtime.integrations["flaky"] = FlakyIntegration(healthy=True)
    runtime.integrations["sick"] = FlakyIntegration(healthy=False)
    runtime.integrations["broken"] = FlakyIntegration(raises=True)
    runtime.disabled_integrations["heygen"] = "not configured"

    reports = {r.name: r for r in await runtime.health()}

    assert reports["database"].ok is True
    assert reports["openai"].ok is False  # not authenticated in this test
    assert reports["flaky"].ok is True
    assert reports["sick"].ok is False
    assert reports["broken"].ok is False
    assert "probe blew up" in reports["broken"].detail
    assert reports["heygen"].ok is False
    assert "disabled" in reports["heygen"].detail
    assert reports["agents"].ok is False  # no manager built here


# -- shutdown -----------------------------------------------------------------


async def test_aclose_denies_pending_approvals(settings, db) -> None:
    """A reviewer who is gone can never answer: fail closed, don't hang."""
    runtime = _runtime(settings, db)
    runtime.approval.policy = ApprovalPolicy.ALWAYS_ASK
    pending = asyncio.create_task(
        runtime.approval.require(
            action="email.send", summary="s", detail={}, requested_by="email_outreach"
        )
    )
    await asyncio.sleep(0)
    assert runtime.approval.pending_ids

    await runtime.aclose()

    with pytest.raises(ApprovalDeniedError, match="shut down"):
        await asyncio.wait_for(pending, timeout=5)
    # The cancellation is on the audit trail, not just in memory.
    assert runtime.approval.audit_log[-1].reason.startswith("Otto shut down")


async def test_aclose_survives_a_failing_integration(settings, db) -> None:
    runtime = _runtime(settings, db)
    good = FlakyIntegration()
    bad = FlakyIntegration(raises=True)
    runtime.integrations.update({"bad": bad, "good": good})

    await runtime.aclose()  # must not raise

    assert bad.closed and good.closed
    assert runtime.integrations == {}
