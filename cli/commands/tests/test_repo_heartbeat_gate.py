# meiva:note
# The retired `heartbeat` service is absent from the PG-free roster, while surviving
# gateway-only and runner-only services stay scoped to their respective capability sets.


from base.cluster.machine import MachineIdentityReader
from base.host.system.tests.fake_commands import fake_host
from base.paths import meiva_home
from cli.database.tests.command_inputs import command_machine as command_machine
from services.supervision.roster import composition, spec


def _annotated_sessions(role: str, *, machine: MachineIdentityReader) -> set[str]:
    return {
        s.session
        for s, _reason in spec.services_for_capabilities_annotated(
            frozenset({role}),
            settings=composition.gate_settings(),
            machine=machine,
            host=fake_host(),
            home=meiva_home(),
        )
    }


def test_heartbeat_is_retired_from_both_rosters(command_machine: MachineIdentityReader) -> None:
    assert "heartbeat" not in _annotated_sessions("gateway", machine=command_machine)
    assert "heartbeat" not in _annotated_sessions("agent-runner", machine=command_machine)


def test_surviving_services_keep_capability_scoping(command_machine: MachineIdentityReader) -> None:
    gateway_sessions = _annotated_sessions("gateway", machine=command_machine)
    runner_sessions = _annotated_sessions("agent-runner", machine=command_machine)
    assert {"gate", "frontend", "memory-indexer", "memory-search"} <= gateway_sessions
    assert {"gate", "frontend", "memory-indexer", "memory-search"}.isdisjoint(runner_sessions)
    assert "agent-host" not in runner_sessions
    assert "agent-host" not in gateway_sessions
