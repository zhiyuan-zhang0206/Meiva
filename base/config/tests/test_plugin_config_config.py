"""The agent model is stored with the agent."""

from base.config import field_names


def test_agent_model_is_not_a_cluster_setting() -> None:
    assert "llm_model" not in field_names()
