"""Child process for the SDK import and boot tests: each scenario needs a fresh interpreter.

Usage: `child_sdk_probes.py <scenario> [arg]`. Imports live inside the scenarios because the
order of the environment edits against the first `import meiva` is part of what is tested.
"""

import os
import sys


def no_context_for_bare_script() -> None:
    import meiva

    print(hasattr(meiva, "context"))


def plain_import_sdk_events(target: str) -> None:
    import json

    import meiva
    from base.telemetry.tests.capture.event_capture import capturing_events

    with capturing_events() as events:
        assert meiva.files.read(target) == "hello"
        rows = [
            {"agent_id": str(event.agent_id), "attributes": event.attributes}
            for event in events.named("sdk_call")
        ]
    print(json.dumps(rows))


def non_agent_import_unbound_context() -> None:
    import importlib
    import os

    os.environ.pop("MEIVA_AGENT_ID", None)
    import meiva
    from meiva.sdk_surface import install, installation, process_context

    assert getattr(meiva, "context", None) is None
    assert installation.installed() is None
    from meiva.support.context import MeivaContext
    from meiva.support.context.clients import ClientSet

    manual = MeivaContext(clients=ClientSet())
    process_context.bind_context(manual)
    importlib.reload(meiva)
    assert meiva.context is manual
    assert installation.installed() is None
    process_context.unbind_context()
    process_context.bind_host_process()
    from meiva.sdk_surface.tests.installation_holder import held_installation

    with held_installation(installation.Installation.bare()):
        meiva.ensure_sdk_surface_installed()
    assert process_context.is_host_process()
    assert getattr(meiva, "context", None) is None
    error = ValueError("retained explicit load failure")
    install.mark_load_failed(error)
    importlib.reload(meiva)
    assert process_context.is_host_process()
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
    from meiva.sdk_surface import agent_identity
    from meiva.support.context import MeivaContext
    from meiva.support.context.identity import AgentIdentity
    from meiva.support.context.tests.agents import agent_uuid

    ambient_id = agent_identity.agent_id()
    context = getattr(meiva, "context", None)
    identity = None if context is None else context.identity
    turn = MeivaContext(identity=AgentIdentity(agent_uuid(5), True))
    outcome: dict[str, object] = {
        "agent_id": None if ambient_id is None else str(ambient_id),
        "owns_loop": None if identity is None else identity.owns_loop,
        "launched_child": agent_identity.is_launched_child(),
        "actor": agent_identity.require_actor() if ambient_id is not None else None,
        "turn_agent_id": str(agent_identity.require_agent_id(turn)),
    }
    try:
        agent_identity.assert_self_action("restart")
    except RuntimeError as exc:
        outcome["self_action"] = str(exc)
    print(json.dumps(outcome))


# meiva:note
# The context a launched script builds from a lite configuration loads no redis, psycopg or
# full-configuration module.
def launched_context_stays_cold() -> None:
    import json

    from meiva import boot

    context = boot.launched_context(env={"MEIVA_AGENT_ID": "01900000-0000-7000-8000-000000000007"})
    assert context is not None
    heavy = ("psycopg", "pydantic_settings", "redis")
    print(
        json.dumps(
            {
                "loaded": sorted(m for m in heavy if m in sys.modules),
            }
        )
    )


# meiva:note
# A process nobody launched as an agent: reads fail fast and no context appears.
def unestablished_identity() -> None:
    import json

    import meiva
    from meiva.sdk_surface import agent_identity

    outcome: dict[str, object] = {"agent_id": agent_identity.agent_id()}
    for name, call in (
        ("require_agent_id", agent_identity.require_agent_id),
        ("require_actor", agent_identity.require_actor),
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


# meiva:note
# The external tool profile precedes a local context's agent id, but not an explicit one. The
# profile is read from the environment once, by the plugin load that builds the installation.
def external_profile_actor() -> None:
    import json

    from base.paths.home import resolve_meiva_home
    from meiva import boot
    from meiva.sdk_surface import agent_identity, process_context
    from meiva.support.context import MeivaContext
    from meiva.support.context.identity import AgentIdentity
    from meiva.support.context.tests.agents import agent_uuid

    process_context.bind_context(
        MeivaContext(
            identity=AgentIdentity(agent_uuid(305), True),
            meiva_home=resolve_meiva_home(),
            environ=os.environ,
        )
    )
    boot.ensure_sdk_surface_installed()
    print(
        json.dumps(
            {
                "local": agent_identity.require_actor(),
                "explicit": agent_identity.require_actor(
                    MeivaContext(identity=AgentIdentity(agent_uuid(306), True))
                ),
            }
        )
    )


# meiva:note
# A profile the SDK cannot parse is a fault in who is calling: the plugin load that reads it
# fails and leaves no installation, so no SDK call is ever admitted under a guessed identity.
def unreadable_external_profile() -> None:
    import json

    from meiva import boot
    from meiva.sdk_surface import installation

    try:
        boot.ensure_sdk_surface_installed()
    except ValueError as exc:
        print(json.dumps({"rejected": True, "installed": installation.installed() is not None}))
        print(type(exc).__name__)
    else:
        print(json.dumps({"rejected": False, "installed": installation.installed() is not None}))


SCENARIOS = {
    "no_context_for_bare_script": no_context_for_bare_script,
    "plain_import_sdk_events": plain_import_sdk_events,
    "non_agent_import_unbound_context": non_agent_import_unbound_context,
    "launched_identity": launched_identity,
    "launched_context_stays_cold": launched_context_stays_cold,
    "unestablished_identity": unestablished_identity,
    "external_profile_actor": external_profile_actor,
    "unreadable_external_profile": unreadable_external_profile,
}

SCENARIOS[sys.argv[1]](*sys.argv[2:])  # pyright: ignore[reportCallIssue]
