"""Unit tests for the TaskLedger workflow engine."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from otto.core.errors import WorkflowError
from otto.core.events import EventBus, EventKind, OttoEvent
from otto.core.types import TaskState
from otto.memory.db import Database
from otto.memory.store import MemoryStores
from otto.workflows.engine import TaskLedger


@pytest.fixture
async def stores(tmp_path: Path):
    db = Database(tmp_path / "otto.db")
    await db.connect()
    yield MemoryStores(db)
    await db.close()


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


@pytest.fixture
def ledger(stores: MemoryStores, bus: EventBus) -> TaskLedger:
    return TaskLedger(stores, bus)


async def _collect(bus: EventBus, n: int) -> list[OttoEvent]:
    events: list[OttoEvent] = []
    gen = bus.subscribe()
    try:
        for _ in range(n):
            events.append(await asyncio.wait_for(anext(gen), timeout=2.0))
    finally:
        await gen.aclose()
    return events


async def test_create_plan_persists_and_reloads(ledger, stores, bus):
    collector = asyncio.create_task(_collect(bus, 1))
    await asyncio.sleep(0)  # let the subscriber attach its queue

    plan = await ledger.create_plan(
        "launch campaign",
        [("find leads", "lead_finder"), ("make video", "video_manager")],
    )
    assert len(plan.tasks) == 2
    assert plan.tasks[0].assignee == "lead_finder"
    assert plan.tasks[0].state is TaskState.PENDING

    # persisted under plan.<id> and plan.current
    assert await stores.kv.get("plan.current") == plan.id
    fresh = TaskLedger(stores, bus)
    reloaded = await fresh.get_current_plan()
    assert reloaded is not None
    assert reloaded.id == plan.id
    assert [t.description for t in reloaded.tasks] == ["find leads", "make video"]

    events = await collector
    assert events[0].kind is EventKind.PLAN_CREATED
    assert events[0].payload["plan_id"] == plan.id


async def test_update_task_transitions_and_retry_counting(ledger, bus):
    plan = await ledger.create_plan("goal", [("step one", "manager")])
    task_id = plan.tasks[0].id

    collector = asyncio.create_task(_collect(bus, 3))
    await asyncio.sleep(0)

    running = await ledger.update_task(plan.id, task_id, state=TaskState.RUNNING)
    assert running.state is TaskState.RUNNING
    assert running.attempts == 0

    failed = await ledger.update_task(plan.id, task_id, state=TaskState.FAILED, error="boom")
    assert failed.attempts == 1
    assert failed.error == "boom"
    assert await ledger.should_retry(failed) is True

    # exhaust the retry budget
    for _ in range(failed.max_attempts - 1):
        failed = await ledger.update_task(plan.id, task_id, state=TaskState.FAILED, error="again")
    assert failed.attempts == failed.max_attempts
    assert await ledger.should_retry(failed) is False

    done = await ledger.update_task(plan.id, task_id, state=TaskState.DONE, result="ok")
    assert done.state is TaskState.DONE
    assert done.result == "ok"
    # DONE does not bump attempts
    assert done.attempts == failed.max_attempts

    # persisted across reload
    reloaded = await ledger.get_plan(plan.id)
    assert reloaded.tasks[0].state is TaskState.DONE
    assert reloaded.tasks[0].attempts == failed.max_attempts

    events = await collector
    assert all(e.kind is EventKind.TASK_UPDATED for e in events)
    assert events[0].payload["state"] == "running"
    assert events[1].payload["state"] == "failed"
    assert events[1].payload["attempts"] == 1


async def test_next_pending_and_missing_lookups(ledger):
    assert await ledger.get_current_plan() is None
    plan = await ledger.create_plan("goal", [("a", "manager"), ("b", "manager")])

    first = await ledger.next_pending(plan.id)
    assert first is not None and first.description == "a"

    await ledger.update_task(plan.id, first.id, state=TaskState.DONE)
    second = await ledger.next_pending(plan.id)
    assert second is not None and second.description == "b"

    await ledger.update_task(plan.id, second.id, state=TaskState.SKIPPED)
    assert await ledger.next_pending(plan.id) is None

    assert await ledger.next_pending("nope") is None
    with pytest.raises(WorkflowError):
        await ledger.update_task(plan.id, "missing-task", state=TaskState.DONE)
    with pytest.raises(WorkflowError):
        await ledger.update_task("missing-plan", first.id, state=TaskState.DONE)
