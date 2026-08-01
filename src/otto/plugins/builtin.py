"""Otto's built-in plugin set: all first-party agents and integrations.

Every agent module exposes ``build(runtime: Runtime) -> OttoAgent``; every
integration entry builds an :class:`~otto.integrations.base.Integration`.
The ``manages`` edges tell the runtime to build children before their
orchestrators (managers consume children via ``OttoAgent.as_tool``).
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import TYPE_CHECKING

from otto.plugins.base import AgentSpec, IntegrationSpec, PluginSet

if TYPE_CHECKING:
    from otto.agents.base import OttoAgent
    from otto.config.settings import Settings
    from otto.integrations.base import Integration
    from otto.runtime import Runtime


# -- integration factories ----------------------------------------------------


def _build_composio(runtime: Runtime) -> Integration:
    from otto.integrations.composio import ComposioMCP

    return ComposioMCP(runtime.settings, runtime.stores.kv)


def _build_clay(runtime: Runtime) -> Integration:
    from otto.integrations.clay import ClayIntegration

    return ClayIntegration(runtime.settings.clay, runtime.stores.kv)


def _build_heygen(runtime: Runtime) -> Integration:
    from otto.integrations.heygen import HeyGenIntegration

    return HeyGenIntegration(runtime.settings.heygen)


def _build_elevenlabs(runtime: Runtime) -> Integration:
    from otto.integrations.elevenlabs import ElevenLabsIntegration

    return ElevenLabsIntegration(runtime.settings.elevenlabs)


def _build_remotion(runtime: Runtime) -> Integration:
    from otto.integrations.remotion import RemotionIntegration

    return RemotionIntegration(runtime.settings.remotion)


# -- enablement predicates ------------------------------------------------------


def _composio_enabled(settings: Settings) -> bool:
    c = settings.composio
    return c.api_key is not None or any(
        (
            c.gmail_mcp_url,
            c.linkedin_mcp_url,
            c.twitter_mcp_url,
            c.youtube_mcp_url,
            c.search_mcp_url,
        )
    )


def _clay_enabled(settings: Settings) -> bool:
    return settings.clay.webhook_url is not None


def _heygen_enabled(settings: Settings) -> bool:
    return settings.heygen.api_key is not None


def _elevenlabs_enabled(settings: Settings) -> bool:
    return settings.elevenlabs.api_key is not None


# -- agent factories --------------------------------------------------------------


def _agent_builder(module: str) -> Callable[[Runtime], OttoAgent]:
    """Import ``otto.agents.<module>`` lazily and call its ``build``."""

    def build(runtime: Runtime) -> OttoAgent:
        mod = importlib.import_module(f"otto.agents.{module}")
        agent: OttoAgent = mod.build(runtime)
        return agent

    return build


def plugin_set() -> PluginSet:
    return PluginSet(
        name="builtin",
        integrations=(
            IntegrationSpec(
                name="composio",
                description="Composio MCP servers (email, LinkedIn, X, YouTube, web search)",
                build=_build_composio,
                enabled=_composio_enabled,
            ),
            IntegrationSpec(
                name="clay",
                description="Clay lead-enrichment via table webhooks",
                build=_build_clay,
                enabled=_clay_enabled,
            ),
            IntegrationSpec(
                name="heygen",
                description="HeyGen avatar video generation (API v3)",
                build=_build_heygen,
                enabled=_heygen_enabled,
            ),
            IntegrationSpec(
                name="elevenlabs",
                description="ElevenLabs text-to-speech",
                build=_build_elevenlabs,
                enabled=_elevenlabs_enabled,
            ),
            IntegrationSpec(
                name="remotion",
                description="Local Remotion motion-graphics projects and rendering",
                build=_build_remotion,
            ),
        ),
        agents=(
            AgentSpec(
                name="lead_finder",
                description="Discovers and manages prospects",
                build=_agent_builder("outreach.lead_finder"),
            ),
            AgentSpec(
                name="lead_enricher",
                description="Enriches leads through Clay",
                build=_agent_builder("outreach.lead_enricher"),
            ),
            AgentSpec(
                name="email_outreach",
                description="Sends and manages email campaigns (Composio Gmail MCP)",
                build=_agent_builder("outreach.email"),
            ),
            AgentSpec(
                name="linkedin_outreach",
                description="Handles LinkedIn outreach (Composio LinkedIn MCP)",
                build=_agent_builder("outreach.linkedin"),
            ),
            AgentSpec(
                name="twitter_outreach",
                description="Manages X/Twitter outreach (Composio Twitter MCP)",
                build=_agent_builder("outreach.twitter"),
            ),
            AgentSpec(
                name="idea_research",
                description="Performs web research through Composio Search MCP",
                build=_agent_builder("research"),
            ),
            AgentSpec(
                name="asset_generator",
                description="Generates avatar videos (HeyGen) and voiceovers (ElevenLabs)",
                build=_agent_builder("video.asset_generator"),
            ),
            AgentSpec(
                name="motion_graphics",
                description="Generates and renders Remotion motion-graphics projects locally",
                build=_agent_builder("video.motion_graphics"),
            ),
            AgentSpec(
                name="youtube_uploader",
                description="Uploads finished videos to YouTube (Composio MCP)",
                build=_agent_builder("video.youtube_uploader"),
            ),
            AgentSpec(
                name="outreach_manager",
                description="Coordinates outreach across all channels",
                build=_agent_builder("outreach.manager"),
                manages=(
                    "lead_finder",
                    "lead_enricher",
                    "email_outreach",
                    "linkedin_outreach",
                    "twitter_outreach",
                ),
            ),
            AgentSpec(
                name="video_manager",
                description="Orchestrates video creation workflows",
                build=_agent_builder("video.manager"),
                manages=("asset_generator", "motion_graphics", "youtube_uploader"),
            ),
            AgentSpec(
                name="manager",
                description="Top-level orchestrator: plans, delegates, tracks, retries",
                build=_agent_builder("manager"),
                manages=("outreach_manager", "video_manager", "idea_research", "lead_finder"),
            ),
        ),
    )
