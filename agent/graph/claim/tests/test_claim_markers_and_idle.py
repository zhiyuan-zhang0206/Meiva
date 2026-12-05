from pathlib import Path

from agent.graph.claim._dispatch import fork_marker_text
from agent.state import AgentState
from base.cluster.machine.tests.identity import machine_identity as machine_identity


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

    from agent.graph.claim.node import claim_will_idle
    from agent.state_channels import CIRCUIT_REASON_BILLING, CircuitState

    fresh = AgentState()
    fresh.messages = [SystemMessage(content="prompt")]
    assert claim_will_idle(fresh)

    parked = AgentState()
    parked.messages = [HumanMessage(content="hello")]
    parked.circuit = CircuitState(open=True, reason=CIRCUIT_REASON_BILLING)
    assert claim_will_idle(parked)


def test_a_native_fork_marker_names_no_directory() -> None:
    text = fork_marker_text("[t] ", "agent:7", 9, None)
    assert text.startswith("[t] You have been forked from agent:7. ")
    assert text.endswith("Continue as agent 9.")
    assert "working directory" not in text


def test_an_external_fork_marker_names_the_childs_workspace() -> None:
    text = fork_marker_text("", "agent:7", 9, Path("/home/meiva/workspaces/9"))
    assert text.endswith(
        "Continue as agent 9. Your working directory is now /home/meiva/workspaces/9."
    )
