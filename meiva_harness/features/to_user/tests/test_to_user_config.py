from __future__ import annotations

from base.host.env.agent_slices import setting_default


def test_the_soft_limit_ships_at_1500_words_per_agent() -> None:
    assert setting_default("to_user_soft_limit_words") == 1500
