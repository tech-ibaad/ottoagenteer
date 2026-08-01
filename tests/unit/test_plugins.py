"""Tests for otto.plugins (registry + builtin plugin set specs).

Note: builtin agent modules are imported lazily inside each spec's build();
these tests only inspect the specs and never call build().
"""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from otto.config.settings import Settings
from otto.core.errors import PluginError
from otto.plugins.base import AgentSpec, IntegrationSpec, PluginSet
from otto.plugins.builtin import plugin_set
from otto.plugins.registry import PluginRegistry

EXPECTED_AGENTS = {
    "manager",
    "outreach_manager",
    "video_manager",
    "idea_research",
    "lead_finder",
    "lead_enricher",
    "email_outreach",
    "linkedin_outreach",
    "twitter_outreach",
    "asset_generator",
    "motion_graphics",
    "youtube_uploader",
}


def _dummy_build(runtime):  # pragma: no cover — never called
    raise AssertionError("build() must not be called in spec tests")


def _plugin_set(name="p1", agent_names=("a1",), integration_names=()):
    return PluginSet(
        name=name,
        agents=tuple(
            AgentSpec(name=n, description=n, build=_dummy_build) for n in agent_names
        ),
        integrations=tuple(
            IntegrationSpec(name=n, description=n, build=_dummy_build)
            for n in integration_names
        ),
    )


class TestPluginRegistry:
    def test_register_and_lookup(self):
        registry = PluginRegistry()
        registry.register(_plugin_set(agent_names=("a1", "a2"), integration_names=("i1",)))
        assert registry.agent("a1").name == "a1"
        assert registry.integration("i1").name == "i1"
        assert {s.name for s in registry.agent_specs} == {"a1", "a2"}
        assert [s.name for s in registry.integration_specs] == ["i1"]

    def test_duplicate_set_errors(self):
        registry = PluginRegistry()
        registry.register(_plugin_set())
        with pytest.raises(PluginError, match="registered twice"):
            registry.register(_plugin_set(agent_names=("other",)))

    def test_agent_name_collision_errors(self):
        registry = PluginRegistry()
        registry.register(_plugin_set(name="p1", agent_names=("a1",)))
        with pytest.raises(PluginError, match="collides"):
            registry.register(_plugin_set(name="p2", agent_names=("a1",)))

    def test_unknown_lookups(self):
        registry = PluginRegistry()
        with pytest.raises(PluginError, match="Unknown agent"):
            registry.agent("ghost")
        with pytest.raises(PluginError, match="Unknown integration"):
            registry.integration("ghost")


class TestBuiltinPluginSet:
    def test_shape(self):
        ps = plugin_set()
        assert ps.name == "builtin"
        assert {s.name for s in ps.agents} == EXPECTED_AGENTS
        assert len(ps.agents) == 12
        assert len(ps.integrations) == 5
        assert {s.name for s in ps.integrations} == {
            "composio",
            "clay",
            "heygen",
            "elevenlabs",
            "remotion",
        }

    def test_manages_edges_resolve(self):
        ps = plugin_set()
        names = {s.name for s in ps.agents}
        for spec in ps.agents:
            for child in spec.manages:
                assert child in names, f"{spec.name} manages unknown agent {child!r}"


class TestEnabledPredicates:
    @staticmethod
    def _spec(name):
        return next(s for s in plugin_set().integrations if s.name == name)

    def test_disabled_on_empty_settings(self, settings: Settings):
        for name in ("composio", "clay", "heygen", "elevenlabs"):
            assert self._spec(name).enabled(settings) is False, name

    def test_remotion_always_enabled(self, settings: Settings):
        assert self._spec("remotion").enabled(settings) is True

    def test_enabled_with_env_style_settings(self, clean_env, monkeypatch, tmp_path):
        monkeypatch.setenv("OTTO_COMPOSIO__API_KEY", "ck-test")
        monkeypatch.setenv("OTTO_CLAY__WEBHOOK_URL", "https://clay.example/webhook")
        monkeypatch.setenv("OTTO_HEYGEN__API_KEY", "hg-test")
        monkeypatch.setenv("OTTO_ELEVENLABS__API_KEY", "el-test")
        settings = Settings(data_dir=tmp_path)
        for name in ("composio", "clay", "heygen", "elevenlabs"):
            assert self._spec(name).enabled(settings) is True, name

    def test_composio_enabled_via_mcp_url_only(self, settings: Settings):
        updated = settings.model_copy(deep=True)
        updated.composio.gmail_mcp_url = "https://mcp.composio.dev/gmail"
        assert self._spec("composio").enabled(updated) is True

    def test_heygen_enabled_via_model_settings(self, settings: Settings):
        updated = settings.model_copy(deep=True)
        updated.heygen.api_key = SecretStr("hg-key")
        assert self._spec("heygen").enabled(updated) is True
