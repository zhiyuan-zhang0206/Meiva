"""`meiva start` probes its daemon health ports before it binds them.

The defect these cover (issue #977): a health port was treated as a per-CLUSTER
fact, but the collision domain is one MACHINE's localhost namespace. Two
agent-runners of the SAME cluster on one machine sharing a loopback namespace
were therefore handed identical ports by construction. One unit's watchdog
probed its own port, was answered by the other unit's daemon, and logged
identity mismatches, each ending "manual intervention needed".

No arithmetic scheme closes that: a later install can bind anything.
Detection is the mechanism that does not require everyone to have agreed in
advance, so the start asks each port who is there while it is still cheap to stop.

What is asserted here is the discrimination, because a gate that refuses too
eagerly is worse than none:

- a port answered by ANOTHER unit's daemon stops the start, before anything is
  launched, naming the occupant and the remedy;
- this unit's own daemon (an idempotent restart), a stray of its own home, and a
  cold port all pass;
- the live port probe preserves the browser's ability to tolerate another
  unit's Chrome. Static checks reject overlapping configured listeners in the
  selected roster while the ports are still free.
"""

from __future__ import annotations

import pytest

from base import config
from base.daemon.health import DaemonProbe
from cli.commands import probe
from cli.commands.lifecycle.start import refuse_occupied_health_ports
from cli.commands.lifecycle.tests.startup.start_harness import StartRun
from services.supervision.roster.service_spec import AGENT_RUNNER, GATEWAY, ServiceSpec

# The gate IS the subject here, so stand the global autouse net down for this
# module (cli/commands/tests/health_port_guard.py:_guard_health_port_gate reports every port free).
pytestmark = pytest.mark.real_health_port_gate


# meiva:note
# A daemon whose probe target is an Meiva `/healthz` (a daemon health port); its identity
# probe answers `answer`, the verdict a dial of that port would have produced.
def _healthz_spec(service: str, port: int, answer: DaemonProbe) -> ServiceSpec:
    return ServiceSpec(
        session=service,
        cmd="x",
        capabilities=AGENT_RUNNER,
        requires_db=True,
        curl_url=f"http://localhost:{port}/healthz",
        health_name=service.replace("-", "_"),
        identity_probe=lambda: answer,
    )


# meiva:note
# A service whose port is NOT in the health-port block (the gateway's `/api/health`, the
# browser's CDP `/json/version`, the frontend).
def _other_endpoint_spec(service: str, url: str, answer: DaemonProbe) -> ServiceSpec:
    return ServiceSpec(
        session=service,
        cmd="x",
        capabilities=GATEWAY,
        requires_db=False,
        curl_url=url,
        identity_probe=lambda: answer,
    )


_FOREIGN = (
    "identity mismatch on http://localhost:8105/healthz: home='/home/meiva/.meiva' != "
    "'/home/other/.meiva' \u2014 another unit's daemon holds this port"
)


# meiva:note
# ─── which verdicts are conflicts ───────────────────────────────────────────────


def test_a_foreign_units_daemon_on_a_health_port_is_a_conflict() -> None:
    indexer = _healthz_spec("memory-indexer", 8105, DaemonProbe.port_taken(_FOREIGN))

    occupied = probe.occupied_health_ports((indexer,))

    assert [o.spec.session for o in occupied] == ["memory-indexer"]
    assert occupied[0].detail == _FOREIGN


# meiva:note
# The idempotent case. `meiva start` over a healthy host re-probes every port it is about
# to use and finds its own daemons: a start that refused here would make restart impossible on
# exactly the hosts that are working.
def test_our_own_running_daemon_is_not_a_conflict() -> None:
    indexer = _healthz_spec("memory-indexer", 8105, DaemonProbe.up("pid 4242"))

    assert probe.occupied_health_ports((indexer,)) == ()


# meiva:note
# DOWN covers both a port nothing answers on and a stray of our OWN home (`probe_daemon`
# reaches the pid arm only after name and home matched). Both are cleared by the launch that
# follows, so neither may stop the start.
def test_a_dead_or_cold_port_is_not_a_conflict() -> None:
    indexer = _healthz_spec(
        "memory-indexer", 8105, DaemonProbe.down("healthz unreachable: URLError: refused")
    )
    ops = _healthz_spec(
        "ops", 8113, DaemonProbe.down("healthz pid=9 != pidfile pid=8 \u2014 a stray process")
    )

    assert probe.occupied_health_ports((indexer, ops)) == ()


# meiva:note
# A terminal verdict on the gateway or the browser is not this gate's business, and folding
# them in would be a regression: the browser healthcheck deliberately tolerates another unit's
# Chrome on the CDP port, so a start that refused would leave a headed box unable to come up.
def test_only_daemon_health_ports_are_gated() -> None:
    gateway = _other_endpoint_spec(
        "gateway", "http://localhost:8000/api/health", DaemonProbe.port_taken("another gateway")
    )
    browser = _other_endpoint_spec(
        "browser", "http://localhost:9222/json/version", DaemonProbe.port_taken("another Chrome")
    )
    indexer = _healthz_spec("memory-indexer", 8105, DaemonProbe.up("pid 1"))

    assert probe.occupied_health_ports((gateway, browser, indexer)) == ()


def test_every_conflicting_port_is_reported_not_just_the_first() -> None:
    specs = (
        _healthz_spec("memory-indexer", 8105, DaemonProbe.port_taken("a")),
        _healthz_spec("ops", 8113, DaemonProbe.port_taken("b")),
    )

    assert [o.spec.session for o in probe.occupied_health_ports(specs)] == ["memory-indexer", "ops"]


# meiva:note
# ─── what the start does with a conflict ───────────────────────────────────────────


def test_a_conflict_on_a_core_daemon_refuses_the_start_and_names_the_remedy(
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent_host = _healthz_spec("agent-host", 8113, DaemonProbe.port_taken(_FOREIGN))

    assert refuse_occupied_health_ports((agent_host,)) == 1

    message = "".join(capsys.readouterr())
    assert "/home/meiva/.meiva" in message
    assert "Stop the listed daemon" in message
    assert "--disable-service agent-host" in message


def test_a_clear_roster_starts_normally(capsys: pytest.CaptureFixture[str]) -> None:
    agent_host = _healthz_spec("agent-host", 8113, DaemonProbe.down("cold"))

    assert refuse_occupied_health_ports((agent_host,)) == 0
    assert capsys.readouterr().err == ""


def test_an_optional_port_conflict_does_not_block_a_core_start() -> None:
    indexer = _healthz_spec("memory-indexer", 8105, DaemonProbe.port_taken(_FOREIGN))

    assert refuse_occupied_health_ports((indexer,)) == 0


# meiva:note
# The gate probes the roster this start launches: a daemon the operator disabled cannot
# block it.
def test_a_disabled_service_is_not_in_the_roster_the_gate_probes(start_run: StartRun) -> None:
    roles = frozenset({"gateway"})
    run = start_run

    full = {spec.session for spec in run.roster(roles)}
    narrowed = {spec.session for spec in run.roster(roles, disabled=("memory-indexer",))}

    assert "memory-indexer" in full
    assert narrowed == full - {"memory-indexer"}


def test_a_legacy_tempo_listener_refuses_start_with_a_tempo_specific_stopgap(
    capsys: pytest.CaptureFixture[str],
) -> None:
    external = "Tempo listeners occupied by external processes at port 14318"
    tempo = _other_endpoint_spec(
        "tempo", "http://127.0.0.1:3200/ready", DaemonProbe.port_taken(external)
    )

    assert refuse_occupied_health_ports((tempo,)) == 1
    message = capsys.readouterr().err
    assert external in message
    assert "--disable-service tempo" in message


def test_cold_station_refuses_loki_and_tempo_using_the_same_grpc_bind(
    start_run: StartRun, capsys: pytest.CaptureFixture[str]
) -> None:
    start_run.declare(gateway=True, agent_runner=False)
    (start_run.home / "lgtm-host").touch()
    config.set_field("lgtm_loki_grpc_port", 29096)
    config.set_field("lgtm_tempo_grpc_port", 29096)
    roster = start_run.roster(frozenset({"gateway"}))
    selected = tuple(spec for spec in roster if spec.session in {"loki", "tempo"})

    assert len(selected) == 2
    assert refuse_occupied_health_ports(selected) == 1
    assert (
        "configured bind 127.0.0.1:29096 overlaps tempo at 127.0.0.1:29096"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize(
    ("service", "field", "value", "host", "bind"),
    [
        (
            "gate",
            "frontend_healthcheck_url",
            "http://localhost:29096",
            "localhost",
            "0.0.0.0:29096",
        ),
        ("frontend", "app_port", 29096, "localhost", "127.0.0.1:29096"),
        ("memory-search", "memory_search_port", 29096, "localhost", "127.0.0.1:29096"),
        ("otel-collector", "otel_collector_metrics_port", 29096, "localhost", "127.0.0.1:29096"),
    ],
)
def test_cold_station_refuses_core_service_listener_conflicting_with_tempo(
    start_run: StartRun,
    capsys: pytest.CaptureFixture[str],
    service: str,
    field: str,
    value: int | str,
    host: str,
    bind: str,
) -> None:
    start_run.declare(gateway=True, agent_runner=False)
    start_run.command.config.set_field("machine_host", host)
    (start_run.home / "lgtm-host").touch()
    config.set_field(field, value)
    config.set_field("lgtm_tempo_grpc_port", 29096)
    selected = start_run.roster(frozenset({"gateway"}), only=(service, "tempo"))

    assert {spec.session for spec in selected} == {service, "tempo"}
    assert refuse_occupied_health_ports(selected) == 1
    assert f"configured bind {bind} overlaps tempo at 127.0.0.1:29096" in capsys.readouterr().err
