"""Otto's top-level ManagerAgent: plans, delegates, tracks, retries."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import structlog
from agents import RunContextWrapper, function_tool

from otto.agents.base import OttoAgent, build_sdk_agent
from otto.agents.context import OttoContext
from otto.core.errors import OttoError
from otto.core.types import TaskState
from otto.workflows.engine import TaskLedger

if TYPE_CHECKING:
    from otto.runtime import Runtime

logger = structlog.get_logger("otto.agents.manager")

CHILD_AGENTS = ("outreach_manager", "video_manager", "idea_research", "lead_finder")
VALID_ASSIGNEES = frozenset(CHILD_AGENTS) | {"manager"}

INSTRUCTIONS = """\
You are Otto, an AI marketing orchestrator. You decompose the user's goal
into a plan and delegate steps to specialist agents.

Specialists (each is a tool):
- call_outreach_manager: leads outreach across email, LinkedIn, and X.
- call_video_manager: end-to-end video production (avatar, faceless, motion
  graphics) and YouTube upload.
- call_idea_research: web research for ideas, markets, and content angles.
- call_lead_finder: discovers prospects matching an ICP.

Process — follow it strictly:
1. FIRST call create_plan to decompose the goal into concrete tasks, each
   assigned to one specialist (or "manager" for steps you handle yourself).
2. Work through tasks in order: delegate each step to the matching
   specialist tool with clear, self-contained instructions.
3. After every step, call mark_task with the outcome (done/failed, plus a
   short result or error).
4. If a step failed and mark_task says it can be retried, retry it with
   ADJUSTED instructions that address the failure; otherwise mark it failed
   and move on or stop, whichever serves the goal better.
5. Finish with an honest summary of what was and was not accomplished.

External actions (emails, posts, uploads, paid generations) require human
approval downstream. NEVER claim an external action happened unless the
tool result explicitly confirms it; a denial or error means it did not.
"""


async def _create_plan(
    ledger: TaskLedger,
    ctx: RunContextWrapper[OttoContext],
    goal: str,
    tasks_json: str,
) -> str:
    """Create the plan for a goal. tasks_json: JSON array of {description, assignee}."""
    try:
        raw = json.loads(tasks_json)
    except json.JSONDecodeError as exc:
        return f"Invalid tasks_json: {exc}"
    if not isinstance(raw, list) or not raw:
        return "tasks_json must be a non-empty JSON array of {description, assignee} objects."
    pairs: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or "description" not in item or "assignee" not in item:
            return f"Each task needs 'description' and 'assignee' keys; got: {item!r}"
        assignee = str(item["assignee"])
        if assignee not in VALID_ASSIGNEES:
            return (
                f"Unknown assignee {assignee!r}. "
                f"Valid assignees: {sorted(VALID_ASSIGNEES)}"
            )
        pairs.append((str(item["description"]), assignee))
    try:
        plan = await ledger.create_plan(goal, pairs)
    except OttoError as exc:
        return f"Could not create plan: {exc}"
    return json.dumps(
        {
            "plan_id": plan.id,
            "goal": plan.goal,
            "tasks": [
                {"task_id": t.id, "description": t.description, "assignee": t.assignee,
                 "state": t.state.value}
                for t in plan.tasks
            ],
        }
    )


async def _get_plan(ledger: TaskLedger, ctx: RunContextWrapper[OttoContext]) -> str:
    """Show the current plan and every task's state."""
    try:
        plan = await ledger.get_current_plan()
    except OttoError as exc:
        return f"Could not load plan: {exc}"
    if plan is None:
        return "No plan exists yet. Call create_plan first."
    return json.dumps(
        {
            "plan_id": plan.id,
            "goal": plan.goal,
            "tasks": [
                {
                    "task_id": t.id,
                    "description": t.description,
                    "assignee": t.assignee,
                    "state": t.state.value,
                    "attempts": t.attempts,
                    "max_attempts": t.max_attempts,
                    "result": t.result,
                    "error": t.error,
                }
                for t in plan.tasks
            ],
        }
    )


async def _mark_task(
    ledger: TaskLedger,
    ctx: RunContextWrapper[OttoContext],
    task_id: str,
    state: str,
    result: str = "",
    error: str = "",
) -> str:
    """Record a task outcome on the current plan (state: pending/running/done/failed/skipped)."""
    try:
        task_state = TaskState(state)
    except ValueError:
        return f"Unknown state {state!r}. Valid: {[s.value for s in TaskState]}"
    try:
        plan = await ledger.get_current_plan()
        if plan is None:
            return "No current plan. Call create_plan first."
        task = await ledger.update_task(
            plan.id,
            task_id,
            state=task_state,
            result=result or None,
            error=error or None,
        )
    except OttoError as exc:
        return f"Could not update task: {exc}"
    if task_state is TaskState.FAILED and await ledger.should_retry(task):
        remaining = task.max_attempts - task.attempts
        return (
            f"Task {task.id} marked failed (attempt {task.attempts}/{task.max_attempts}). "
            f"{remaining} retry(ies) left: retry it now with adjusted instructions that "
            f"address the failure, then mark the outcome again."
        )
    return (
        f"Task {task.id} marked {task_state.value} "
        f"(attempts {task.attempts}/{task.max_attempts})."
    )


def build(runtime: Runtime) -> OttoAgent:
    context: OttoContext = runtime.context
    ledger = TaskLedger(runtime.stores, runtime.bus)

    async def create_plan(
        ctx: RunContextWrapper[OttoContext], goal: str, tasks_json: str
    ) -> str:
        """Create a plan: tasks_json is a JSON array of {description, assignee} objects."""
        return await _create_plan(ledger, ctx, goal, tasks_json)

    async def get_plan(ctx: RunContextWrapper[OttoContext]) -> str:
        """Show the current plan with each task's state, attempts, and results."""
        return await _get_plan(ledger, ctx)

    async def mark_task(
        ctx: RunContextWrapper[OttoContext],
        task_id: str,
        state: str,
        result: str = "",
        error: str = "",
    ) -> str:
        """Record a task outcome (state: pending/running/done/failed/skipped)."""
        return await _mark_task(ledger, ctx, task_id, state, result, error)

    tools = [runtime.agent(name).as_tool() for name in CHILD_AGENTS]
    tools += [
        function_tool(create_plan, name_override="create_plan"),
        function_tool(get_plan, name_override="get_plan"),
        function_tool(mark_task, name_override="mark_task"),
    ]
    agent = build_sdk_agent(
        name="manager",
        instructions=INSTRUCTIONS,
        context=context,
        tools=tools,
    )
    return OttoAgent(
        name="manager",
        description="Top-level orchestrator: plans, delegates, tracks, retries",
        agent=agent,
    )
