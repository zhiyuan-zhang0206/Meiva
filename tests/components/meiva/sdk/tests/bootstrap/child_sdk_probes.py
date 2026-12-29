"""Child process for the SDK import and boot tests: each scenario needs a fresh interpreter.

Usage: `child_sdk_probes.py <scenario> [arg]`. Imports live inside the scenarios because the
order of the environment edits against the first `import meiva` is part of what is tested.
"""

import os
import sys


def non_agent_import_unbound_context() -> None:
    import importlib

    os.environ.pop("MEIVA_AGENT_ID", None)
    import meiva
    from meiva.sdk_surface.context.installation import state as installation
    from meiva.sdk_surface.context.process import process_context
    from meiva.sdk_surface.lifecycle import install

    assert getattr(meiva, "context", None) is None
    assert installation.installed() is None
    from meiva.sdk_surface.context.process.model.clients import ClientSet
    from meiva.sdk_surface.context.process.model.context import MeivaContext

    manual = MeivaContext(clients=ClientSet())
    process_context.bind_context(manual)
    importlib.reload(meiva)
    assert meiva.context is manual
    assert installation.installed() is None
    process_context.unbind_context()
    from meiva.sdk_surface.context.installation.tests.installation_holder import held_installation

    with held_installation(installation.Installation.bare()):
        meiva.ensure_sdk_surface_installed()
    assert getattr(meiva, "context", None) is None
    error = ValueError("retained explicit load failure")
    install.mark_load_failed(error)
    importlib.reload(meiva)
    assert getattr(meiva, "context", None) is None
    try:
        meiva.ensure_sdk_surface_installed()
    except ValueError as caught:
        assert caught is error
    else:
        raise AssertionError("explicit loading hid its prior failure")


# meiva:note
# What the launch environment makes of the process: the context, its loop flag, the child test.
def launched_identity() -> None:
    import json

    import meiva
    from base.api_contracts.runtime.agent.identity import AgentIdentity
    from base.tests.agent_ids import agent_uuid
    from meiva.sdk_surface.context.process import agent_identity
    from meiva.sdk_surface.context.process.model.context import MeivaContext

    ambient_id = agent_identity.agent_id()
    context: object = getattr(meiva, "context", None)
    assert context is None or isinstance(context, MeivaContext)
    identity = None if context is None else context.identity
    turn = MeivaContext(identity=AgentIdentity(agent_uuid(5), True))
    outcome: dict[str, object] = {
        "agent_id": None if ambient_id is None else str(ambient_id),
        "owns_loop": None if identity is None else identity.owns_loop,
        "launched_child": agent_identity.is_launched_child(),
        "turn_agent_id": str(agent_identity.require_agent_id(turn)),
    }
    try:
        agent_identity.assert_self_action("restart")
    except RuntimeError as exc:
        outcome["self_action"] = str(exc)
    print(json.dumps(outcome))


# meiva:note
# A process nobody launched as an agent: reads fail fast and no context appears.
def unestablished_identity() -> None:
    import json

    import meiva
    from meiva.sdk_surface.context.process import agent_identity

    outcome: dict[str, object] = {"agent_id": agent_identity.agent_id()}
    for name, call in (
        ("require_agent_id", agent_identity.require_agent_id),
        ("assert_self_action", lambda: agent_identity.assert_self_action("terminate")),
        ("context", lambda: meiva.context),
    ):
        try:
            call()
        except (RuntimeError, AttributeError) as exc:
            outcome[name] = str(exc)
    outcome["launched_child"] = agent_identity.is_launched_child()
    outcome["has_context"] = getattr(meiva, "context", None) is not None
    print(json.dumps(outcome))


SCENARIOS = {
    "non_agent_import_unbound_context": non_agent_import_unbound_context,
    "launched_identity": launched_identity,
    "unestablished_identity": unestablished_identity,
}

SCENARIOS[sys.argv[1]](*sys.argv[2:])  # pyright: ignore[reportCallIssue]
