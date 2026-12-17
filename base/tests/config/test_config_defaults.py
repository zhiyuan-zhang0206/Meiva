from __future__ import annotations


def test_agent_model_is_not_a_cluster_setting() -> None:
    from base.config.domains.lm import LmSettings

    assert "llm_model" not in LmSettings.model_fields
