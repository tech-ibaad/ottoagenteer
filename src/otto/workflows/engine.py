"""Persistent task ledger the ManagerAgent drives via tools.

Plans and their tasks are Pydantic models (:class:`~otto.core.types.Plan`,
:class:`~otto.core.types.PlannedTask`) persisted as JSON documents in the
key/value store. The ledger contains no LLM calls — it is pure asyncio +
pydantic bookkeeping that emits progress events onto the bus.
"""

from __future__ import annotations

import structlog

from otto.core.errors import WorkflowError
from otto.core.events import EventBus, EventKind
from otto.core.types import Plan, PlannedTask, TaskState, utcnow
from otto.memory.store import MemoryStores

logger = structlog.get_logger("otto.workflows.engine")

CURRENT_PLAN_KEY = "plan.current"


def plan_key(plan_id: str) -> str:
    """KV key holding one serialised plan (also read by ``otto plan``)."""
    return f"plan.{plan_id}"


class TaskLedger:
    """Create, persist, and update multi-step plans."""

    def __init__(self, stores: MemoryStores, bus: EventBus) -> None:
        self._stores = stores
        self._bus = bus

    async def create_plan(self, goal: str, tasks: list[tuple[str, str]]) -> Plan:
        """Create and persist a plan from (description, assignee) pairs."""
        plan = Plan(
            goal=goal,
            tasks=[PlannedTask(description=desc, assignee=assignee) for desc, assignee in tasks],
        )
        await self._save(plan)
        await self._stores.kv.set(CURRENT_PLAN_KEY, plan.id)
        self._bus.emit(
            EventKind.PLAN_CREATED,
            "task_ledger",
            plan_id=plan.id,
            goal=goal,
            tasks=[{"id": t.id, "description": t.description, "assignee": t.assignee}
                   for t in plan.tasks],
        )
        logger.info("plan_created", plan_id=plan.id, goal=goal, task_count=len(plan.tasks))
        return plan

    async def get_plan(self, plan_id: str) -> Plan | None:
        raw = await self._stores.kv.get(plan_key(plan_id))
        return Plan.model_validate_json(raw) if raw else None

    async def get_current_plan(self) -> Plan | None:
        plan_id = await self._stores.kv.get(CURRENT_PLAN_KEY)
        if not plan_id:
            return None
        return await self.get_plan(plan_id)

    async def update_task(
        self,
        plan_id: str,
        task_id: str,
        *,
        state: TaskState,
        result: str | None = None,
        error: str | None = None,
    ) -> PlannedTask:
        """Transition one task, persist the plan, emit TASK_UPDATED."""
        plan = await self.get_plan(plan_id)
        if plan is None:
            raise WorkflowError(f"Plan {plan_id!r} not found", workflow="task_ledger")
        task = next((t for t in plan.tasks if t.id == task_id), None)
        if task is None:
            raise WorkflowError(
                f"Task {task_id!r} not found in plan {plan_id!r}",
                workflow="task_ledger",
                failed_step=task_id,
            )
        task.state = state
        if state is TaskState.FAILED:
            task.attempts += 1
        if result is not None:
            task.result = result
        if error is not None:
            task.error = error
        task.updated_at = utcnow()
        await self._save(plan)
        self._bus.emit(
            EventKind.TASK_UPDATED,
            "task_ledger",
            plan_id=plan.id,
            task_id=task.id,
            state=state.value,
            attempts=task.attempts,
            result=result,
            error=error,
        )
        logger.info(
            "task_updated", plan_id=plan.id, task_id=task.id, state=state.value,
            attempts=task.attempts,
        )
        return task

    async def next_pending(self, plan_id: str) -> PlannedTask | None:
        plan = await self.get_plan(plan_id)
        if plan is None:
            return None
        return next((t for t in plan.tasks if t.state is TaskState.PENDING), None)

    async def should_retry(self, task: PlannedTask) -> bool:
        return task.attempts < task.max_attempts

    async def _save(self, plan: Plan) -> None:
        await self._stores.kv.set(plan_key(plan.id), plan.model_dump_json())
