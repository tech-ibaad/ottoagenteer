"""Tests for otto.core.events.EventBus."""

from __future__ import annotations

import asyncio
import contextlib

from otto.core.events import EventBus, EventKind, OttoEvent


def _event(**payload) -> OttoEvent:
    return OttoEvent(kind=EventKind.STATUS, source="test", payload=payload)


async def _started_subscription(bus: EventBus):
    """Return (agen, first_event_task) with the queue registered on the bus."""
    agen = bus.subscribe()
    task = asyncio.create_task(agen.__anext__())
    await asyncio.sleep(0)  # let the generator run to its first queue.get()
    return agen, task


async def test_fan_out_to_two_subscribers(bus: EventBus):
    agen1, task1 = await _started_subscription(bus)
    agen2, task2 = await _started_subscription(bus)

    bus.publish(_event(n=1))

    got1 = await asyncio.wait_for(task1, timeout=5)
    got2 = await asyncio.wait_for(task2, timeout=5)
    assert got1.payload == {"n": 1}
    assert got2.payload == {"n": 1}
    await agen1.aclose()
    await agen2.aclose()


async def test_bounded_queue_drops_when_full():
    bus = EventBus(max_queue_size=4)
    agen, task = await _started_subscription(bus)
    # Consume the first event so the pending __anext__ resolves cleanly.
    bus.publish(_event(n=0))
    await asyncio.wait_for(task, timeout=5)

    # Without a consumer, only 4 events fit; the rest are dropped.
    for i in range(7):
        bus.publish(_event(n=i))
    assert bus.dropped == 3

    # The 4 queued events are still deliverable in order.
    received = [await asyncio.wait_for(agen.__anext__(), timeout=5) for _ in range(4)]
    assert [e.payload["n"] for e in received] == [0, 1, 2, 3]
    await agen.aclose()


async def test_emit_convenience(bus: EventBus):
    agen, task = await _started_subscription(bus)
    bus.emit(EventKind.ERROR, "worker", reason="boom", code=7)
    event = await asyncio.wait_for(task, timeout=5)
    assert event.kind is EventKind.ERROR
    assert event.source == "worker"
    assert event.payload == {"reason": "boom", "code": 7}
    await agen.aclose()


async def test_unsubscribe_on_generator_close(bus: EventBus):
    agen, task = await _started_subscription(bus)
    assert len(bus._queues) == 1
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await agen.aclose()
    assert len(bus._queues) == 0
    # Publishing after close does not queue or drop anything.
    bus.publish(_event())
    assert bus.dropped == 0
