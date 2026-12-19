"""The preloaded-skills setting: its owner default and its per-agent overlay."""

from __future__ import annotations

from base.host.env.agent_slices import per_agent_field_names, setting_default


def test_field_default_is_empty() -> None:
    """The shipped default preloads nothing — opt-in per agent/preset."""
    assert setting_default("skills_to_expand_at_start") == []


def test_field_is_per_agent_overridable() -> None:
    """A spawner must be able to overlay it onto one worker (like the index)."""
    assert "skills_to_expand_at_start" in per_agent_field_names()
