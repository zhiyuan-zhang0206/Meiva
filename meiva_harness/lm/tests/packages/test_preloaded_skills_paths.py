"""The preloaded-skills setting: its owner default."""

from __future__ import annotations

from base.host.env.agent_slices import setting_default


def test_field_default_is_empty() -> None:
    """The shipped default preloads nothing — opt-in per agent/preset."""
    assert setting_default("skills_to_expand_at_start") == []
