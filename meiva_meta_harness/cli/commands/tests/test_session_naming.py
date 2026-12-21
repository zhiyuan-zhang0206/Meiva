from meiva_meta_harness.host.env.names import session_name


def test_session_name_has_meiva_prefix_and_no_cluster_or_machine() -> None:
    assert session_name("gateway") == "meiva-gateway"
    assert session_name("agent-42") == "meiva-agent-42"
