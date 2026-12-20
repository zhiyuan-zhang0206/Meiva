from base.cluster.tests.machine_identity import machine_identity as machine_identity
from meiva_harness.agent.state import AgentState


def test_by_who_self_returns_yourself():
    from base.agents.messages.lifecycle_text import by_who

    assert by_who("self") == "yourself"


def test_by_who_uppercase_self_passthrough():
    from base.agents.messages.lifecycle_text import by_who

    assert by_who("SELF") == "SELF"
    assert by_who("Self") == "Self"
    assert by_who("SELF:UPDATE") == "SELF:UPDATE"


def test_by_who_external_source_passthrough():
    from base.agents.messages.lifecycle_text import by_who

    assert by_who("user") == "user"
    assert by_who("user") == "user"
    assert by_who("agent:42") == "agent:42"
    assert by_who("system") == "system"


def test_by_who_self_prefix_does_not_match_self():
    from base.agents.messages.lifecycle_text import by_who

    assert by_who("selfish") == "selfish"
    assert by_who("self_other") == "self_other"
    assert by_who("self:other") == "self:other"


def test_claim_will_idle_shares_the_impl_and_wrapper_contract() -> None:
    from langchain_core.messages import HumanMessage, SystemMessage

    from meiva_harness.agent.graph.claim.node import claim_will_idle

    fresh = AgentState()
    fresh.messages = [SystemMessage(content="prompt")]
    assert claim_will_idle(fresh)

    halted = AgentState()
    halted.messages = [HumanMessage(content="hello")]
    halted.halted = True
    assert claim_will_idle(halted)
