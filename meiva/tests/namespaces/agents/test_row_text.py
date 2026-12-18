from meiva.agents import AgentRow


def test_agent_row_contains_only_peer_identity() -> None:
    row = AgentRow(uuid="0190a000-0000-7000-8000-000000000017", alias=17, label="Peer")
    assert row.model_dump() == {
        "uuid": "0190a000-0000-7000-8000-000000000017",
        "alias": 17,
        "label": "Peer",
    }
