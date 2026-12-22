from base.cluster.tests.machine_identity import machine_identity as machine_identity
from meiva_harness.agent.state import AgentState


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
