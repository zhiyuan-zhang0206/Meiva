# meiva:note
# meiva.sdk_surface.context.process.agent_identity — the identity read off the bound context, and the owns_loop
# guard.
#
# The guard is the safety behavior the launched-script work added: a background script
# (owns_loop=False) must not drive the agent's turn loop, so the lifecycle self-actions refuse
# there. These tests lock the guard so a future edit that drops the guard call or inverts the
# condition (which would silently reopen the watcher-compacts-its-own-agent bug) fails loudly.
#
# The identity a process establishes from its launch environment (`MEIVA_AGENT_ID`) is read in
# fresh interpreters whose environment the test sets (`probe_runner`); everything else binds a
# real context or hands an explicit one to the call.


import json

import pytest

import meiva
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid
from meiva.tests.fixtures.pin_agent import pin_agent
from tests.components.meiva.sdk.tests.bootstrap.probe_runner import run_probe


def _probe(scenario: str, env: dict[str, str]) -> dict[str, object]:
    result = run_probe(scenario, env=env)
    assert result.returncode == 0, result.stderr
    parsed = object_of(json.loads, result.stdout.strip().splitlines()[-1])
    assert is_object_dict(parsed)
    return parsed


def test_the_launch_environment_establishes_a_non_owning_identity() -> None:
    # meiva:note
    # A watcher / persistent-shell / schedule child: MEIVA_AGENT_ID forwarded in the env, no
    # explicit establish. Reading the identity establishes it from the env as a non-owner and
    # is_launched_child reports True — the signal that gates the lazy plugin-namespace load in
    # meiva.__getattr__.
    outcome = _probe("launched_identity", {"MEIVA_AGENT_ID": str(agent_uuid(42))})
    assert (outcome["agent_id"], outcome["owns_loop"], outcome["launched_child"]) == (
        str(agent_uuid(42)),
        False,
        True,
    )
    # meiva:note
    # Turn metadata handed in explicitly never grants a launched script the turn loop.
    assert outcome["turn_agent_id"] == str(agent_uuid(5))
    assert "background script" in str(outcome["self_action"])


# meiva:note
# gateway / cli / ad-hoc `python -c`: no MEIVA_AGENT_ID, no identity -> not a child, so
# meiva.__getattr__ keeps fail-fast on unknown meiva.X, and `meiva.context` does not exist (the
# way `meiva.state` does not exist outside an exec turn).
def test_a_process_nobody_launched_has_no_identity_and_no_context() -> None:
    outcome = _probe("unestablished_identity", {})
    assert outcome["agent_id"] is None
    assert "no established agent identity" in str(outcome["require_agent_id"])
    assert "established agent identity" in str(outcome["assert_self_action"])
    assert "meiva.context requires an execution child" in str(outcome["context"])
    assert outcome["launched_child"] is False
    assert outcome["has_context"] is False


def test_compact_refuses_from_launched_script() -> None:
    pin_agent(1, owns_loop=False)
    with pytest.raises(RuntimeError, match="can only be called from inside an agent process"):
        meiva.self.compact("summary")


def test_compact_refuses_on_an_external_harness() -> None:
    from base.api_contracts.runtime.agent.agent_contract import Harness

    pin_agent(1, owns_loop=True, harness=Harness.CLAUDE_CODE)
    with pytest.raises(
        RuntimeError, match=r"only supported on the Meiva Harness \('meiva'\)"
    ) as exc_info:
        meiva.self.compact("summary")
    assert "/compact" in str(exc_info.value)
