"""Agent construction and streaming helpers.

Every Otto agent is a thin, typed wrapper (:class:`OttoAgent`) around an
Agents-SDK ``Agent[OttoContext]`` built through :func:`build_sdk_agent` so
model defaults, context typing, and naming stay consistent. The streaming
bridge (:func:`run_streamed_to_bus`) republishes SDK stream events onto
Otto's :class:`~otto.core.events.EventBus`, which is what the TUI renders.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agents import Agent, ModelSettings, Runner, Tool
from agents.memory import Session
from agents.result import RunResultStreaming
from agents.stream_events import StreamEvent
from openai.types.responses import ResponseTextDeltaEvent

from otto.agents.context import OttoContext
from otto.core.errors import AgentError, OttoError
from otto.core.events import EventKind

DEFAULT_MAX_TURNS = 30


@dataclass(slots=True)
class OttoAgent:
    """An SDK agent plus Otto-level metadata."""

    name: str  # Otto identifier, e.g. "manager", "lead_finder"
    description: str
    agent: Agent[OttoContext]

    def as_tool(self, *, tool_name: str | None = None, tool_description: str | None = None) -> Tool:
        """Expose this agent as a callable tool for an orchestrating agent."""
        return self.agent.as_tool(
            tool_name=tool_name or f"call_{self.name}",
            tool_description=tool_description or self.description,
        )


def build_sdk_agent(
    *,
    name: str,
    instructions: str,
    context: OttoContext | None = None,
    model: str | None = None,
    tools: list[Tool] | None = None,
    handoffs: list[Any] | None = None,
    mcp_servers: list[Any] | None = None,
    handoff_description: str | None = None,
    output_type: type[Any] | None = None,
    model_settings: ModelSettings | None = None,
) -> Agent[OttoContext]:
    """Construct an SDK Agent with Otto's defaults applied.

    ``model`` falls back to ``settings.openai.model_for(name)`` when a context
    is provided — a per-agent override, else the manager model for
    orchestrators, else the default model — and to the SDK default otherwise.
    """
    resolved_model = model
    if resolved_model is None and context is not None:
        resolved_model = context.settings.openai.model_for(name)
    return Agent[OttoContext](
        name=name,
        instructions=instructions,
        model=resolved_model,
        tools=tools or [],
        handoffs=handoffs or [],
        mcp_servers=mcp_servers or [],
        handoff_description=handoff_description,
        output_type=output_type,
        model_settings=model_settings if model_settings is not None else ModelSettings(),
        mcp_config={"convert_schemas_to_strict": True},
    )


async def run_streamed_to_bus(
    otto_agent: OttoAgent,
    input_text: str,
    context: OttoContext,
    *,
    session: Session | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    on_progress: Callable[[RunResultStreaming], None] | None = None,
) -> RunResultStreaming:
    """Run an agent, forwarding every stream event to the event bus.

    The stream MUST be consumed to completion for the SDK to finish session
    persistence — do not break out of the loop early.

    ``on_progress`` is called after each event with the live result; raising
    from it (as the budget guard does) aborts the run. Otto errors propagate
    unwrapped so callers can tell a budget stop from a model failure.
    """
    bus = context.bus
    bus.emit(EventKind.AGENT_STARTED, otto_agent.name, input=input_text[:500])
    result = Runner.run_streamed(
        otto_agent.agent,
        input_text,
        context=context,
        session=session,
        max_turns=max_turns,
    )
    current_agent = otto_agent.name
    try:
        async for event in result.stream_events():
            _publish_stream_event(event, current_agent, context)
            if event.type == "agent_updated_stream_event":
                current_agent = event.new_agent.name
            if on_progress is not None:
                on_progress(result)
    except OttoError as exc:
        # A deliberate stop (budget, approval) is not a model failure: keep
        # the type so the caller can report it accurately.
        bus.emit(EventKind.AGENT_FAILED, current_agent, error=str(exc))
        raise
    except Exception as exc:
        bus.emit(EventKind.AGENT_FAILED, current_agent, error=str(exc))
        raise AgentError(
            f"Agent run failed: {exc}", agent_name=current_agent, retryable=False
        ) from exc

    bus.emit(
        EventKind.AGENT_FINISHED,
        otto_agent.name,
        final_output=_summarise_output(result.final_output),
    )
    return result


def _publish_stream_event(event: StreamEvent, source: str, context: OttoContext) -> None:
    bus = context.bus
    if event.type == "raw_response_event":
        if isinstance(event.data, ResponseTextDeltaEvent):
            bus.emit(EventKind.AGENT_DELTA, source, delta=event.data.delta)
    elif event.type == "run_item_stream_event":
        item = event.item
        if item.type == "tool_call_item":
            raw = getattr(item, "raw_item", None)
            bus.emit(
                EventKind.TOOL_CALLED,
                source,
                tool=getattr(raw, "name", item.type),
            )
        elif item.type == "tool_call_output_item":
            output = getattr(item, "output", "")
            bus.emit(EventKind.TOOL_RESULT, source, output=str(output)[:500])
    elif event.type == "agent_updated_stream_event":
        bus.emit(EventKind.AGENT_HANDOFF, source, new_agent=event.new_agent.name)


def _summarise_output(output: Any) -> str:
    text = output if isinstance(output, str) else repr(output)
    return text[:2000]
