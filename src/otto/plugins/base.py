"""Plugin contracts.

Otto is assembled from *plugin sets*: bundles of agent and integration
specs. Built-ins ship as the ``otto.plugins.builtin`` plugin set; third
parties publish an ``otto.plugins`` entry point resolving to a
:class:`PluginSet` (or a zero-arg callable returning one).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from otto.integrations.base import Integration

if TYPE_CHECKING:
    from otto.agents.base import OttoAgent
    from otto.config.settings import Settings
    from otto.runtime import Runtime


def _always_enabled(_: Settings) -> bool:
    return True


@dataclass(frozen=True, slots=True)
class AgentSpec:
    """Declares one agent: how to build it and where it sits in the tree."""

    name: str
    description: str
    build: Callable[[Runtime], OttoAgent]
    #: Names of agents this one orchestrates (used to wire agent-as-tool edges).
    manages: tuple[str, ...] = ()
    enabled: Callable[[Settings], bool] = _always_enabled


@dataclass(frozen=True, slots=True)
class IntegrationSpec:
    """Declares one integration and the config predicate that enables it."""

    name: str
    description: str
    build: Callable[[Runtime], Integration]
    enabled: Callable[[Settings], bool] = _always_enabled


@dataclass(frozen=True, slots=True)
class PluginSet:
    """A named bundle of agents and integrations contributed together."""

    name: str
    agents: tuple[AgentSpec, ...] = field(default=())
    integrations: tuple[IntegrationSpec, ...] = field(default=())
    metadata: dict[str, Any] = field(default_factory=dict)
