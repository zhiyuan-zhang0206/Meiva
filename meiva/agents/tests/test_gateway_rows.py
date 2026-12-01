from __future__ import annotations

from meiva import agents
from meiva.agents import gateway_rows


def test_a_neighbor_row_reads_an_integer_score_as_a_number():
    neighbor = gateway_rows.neighbor_from_row(
        {"agent_id": 7, "label": None, "status": "running", "depth": 1, "score": 0}
    )
    assert neighbor == agents.Neighbor(
        agent_id=7, label=None, status=agents.AgentStatus.RUNNING, depth=1, score=0.0
    )
