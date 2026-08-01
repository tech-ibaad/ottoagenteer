"""Plugin registry: collects plugin sets, validates them, and resolves specs.

Discovery order:

1. Built-in plugin set (``otto.plugins.builtin``), registered explicitly.
2. Every installed distribution exposing an ``otto.plugins`` entry point.

Name collisions are errors — plugins must not silently shadow each other.
"""

from __future__ import annotations

from importlib.metadata import entry_points

import structlog

from otto.core.errors import PluginError
from otto.plugins.base import AgentSpec, IntegrationSpec, PluginSet

logger = structlog.get_logger("otto.plugins")

ENTRY_POINT_GROUP = "otto.plugins"


class PluginRegistry:
    def __init__(self) -> None:
        self._sets: dict[str, PluginSet] = {}
        self._agents: dict[str, AgentSpec] = {}
        self._integrations: dict[str, IntegrationSpec] = {}

    # -- registration -------------------------------------------------------

    def register(self, plugin_set: PluginSet) -> None:
        if plugin_set.name in self._sets:
            raise PluginError(f"Plugin set {plugin_set.name!r} registered twice")
        for agent_spec in plugin_set.agents:
            if agent_spec.name in self._agents:
                raise PluginError(
                    f"Agent {agent_spec.name!r} from plugin set {plugin_set.name!r} "
                    f"collides with an already-registered agent"
                )
        for integration_spec in plugin_set.integrations:
            if integration_spec.name in self._integrations:
                raise PluginError(
                    f"Integration {integration_spec.name!r} from plugin set "
                    f"{plugin_set.name!r} collides with an already-registered integration"
                )
        self._sets[plugin_set.name] = plugin_set
        self._agents.update({spec.name: spec for spec in plugin_set.agents})
        self._integrations.update({spec.name: spec for spec in plugin_set.integrations})
        logger.info(
            "plugin_set_registered",
            plugin_set=plugin_set.name,
            agents=[s.name for s in plugin_set.agents],
            integrations=[s.name for s in plugin_set.integrations],
        )

    def discover(self) -> None:
        """Load plugin sets from installed ``otto.plugins`` entry points."""
        for entry_point in entry_points(group=ENTRY_POINT_GROUP):
            if entry_point.value.startswith("otto.plugins.builtin"):
                continue  # built-ins are registered explicitly at startup
            try:
                loaded = entry_point.load()
                plugin_set = loaded() if callable(loaded) else loaded
                if not isinstance(plugin_set, PluginSet):
                    raise PluginError(
                        f"Entry point {entry_point.name!r} did not produce a PluginSet"
                    )
                self.register(plugin_set)
            except PluginError:
                raise
            except Exception as exc:
                raise PluginError(
                    f"Failed to load plugin entry point {entry_point.name!r}: {exc}"
                ) from exc

    # -- resolution ---------------------------------------------------------

    def agent(self, name: str) -> AgentSpec:
        try:
            return self._agents[name]
        except KeyError:
            raise PluginError(f"Unknown agent {name!r}") from None

    def integration(self, name: str) -> IntegrationSpec:
        try:
            return self._integrations[name]
        except KeyError:
            raise PluginError(f"Unknown integration {name!r}") from None

    @property
    def agent_specs(self) -> list[AgentSpec]:
        return list(self._agents.values())

    @property
    def integration_specs(self) -> list[IntegrationSpec]:
        return list(self._integrations.values())
