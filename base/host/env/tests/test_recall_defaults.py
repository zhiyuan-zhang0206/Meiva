from __future__ import annotations

from base.host.env.agent_slices import setting_default


def test_skill_recall_offers_early_and_treats_peers_like_the_user() -> None:
    # A missed skill costs rework, an extra suggestion one line, so both cuts are low.
    assert setting_default("skill_recall_threshold") == 0.30
    assert setting_default("skill_recall_peer_threshold") == 0.30
    assert setting_default("skill_recall_max") == 8
    assert setting_default("skill_recall_peer_gate_work_floor") == 0.15
