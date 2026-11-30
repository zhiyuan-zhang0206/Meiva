# meiva:note
# The roster and its gates act on the home they are handed, not on the process's own: every case
# builds the roster for a home under `tmp_path` that is not the environment's.

from __future__ import annotations

import shlex
from functools import partial
from pathlib import Path

import pytest

from base import config
from base.cluster.machine.tests.identity import MachineIdentitySetter
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.cluster.machine.tests.identity import set_machine_identity as set_machine_identity
from base.host.system.tests.fake_commands import fake_host
from base.paths import otel_collector_active_config, otel_collector_binary
from base.telemetry.lgtm_local import BACKENDS, LgtmSettings, service_argv
from services.desktop.browser.profile import profile_dir
from services.supervision.healthchecks.gate import probe as gate_probe
from services.supervision.roster import composition, spec
from services.supervision.roster.service_spec import ServiceSpec


def _service(home: Path, session: str) -> ServiceSpec:
    return next(s for s in composition.build_services(home=home) if s.session == session)


def test_the_roster_binds_the_probes_and_paths_of_the_home_it_is_built_for(tmp_path: Path) -> None:
    other = tmp_path / "another-home"
    other.mkdir()

    gate = _service(other, "gate").identity_probe
    browser = _service(other, "browser").identity_probe
    collector = _service(other, "otel-collector")

    assert isinstance(gate, partial) and gate.func is gate_probe
    assert gate.keywords == {"home": other}
    assert isinstance(browser, partial)
    assert browser.args[1] == profile_dir(other)
    assert str(otel_collector_binary(other)) in collector.cmd
    assert str(otel_collector_active_config(other)) in collector.cmd
    assert collector.config_inputs == (otel_collector_active_config(other),)


def test_the_collector_launch_command_is_stable_as_converge_updates_its_active_config(
    tmp_path: Path,
) -> None:
    active = otel_collector_active_config(tmp_path)
    active.parent.mkdir()
    before = _service(tmp_path, "otel-collector")
    active.write_text("receivers: {}")

    collector = _service(tmp_path, "otel-collector")

    assert shlex.split(collector.cmd) == [
        str(otel_collector_binary(tmp_path)),
        "--config",
        str(active),
    ]
    assert collector.cmd == before.cmd
    assert collector.config_inputs == before.config_inputs == (active,)


def test_a_marker_in_the_handed_home_makes_it_the_observability_station(
    tmp_path: Path, set_machine_identity: MachineIdentitySetter
) -> None:
    marked, unmarked = tmp_path / "marked", tmp_path / "unmarked"
    marked.mkdir()
    unmarked.mkdir()
    (marked / "lgtm-host").touch()
    machine = set_machine_identity(role="gateway")

    gates = composition.gate_settings()
    marked_reason = spec.gate_reason(
        _service(marked, "loki"), settings=gates, machine=machine, host=fake_host(), home=marked
    )
    unmarked_reason = spec.gate_reason(
        _service(unmarked, "loki"), settings=gates, machine=machine, host=fake_host(), home=unmarked
    )

    assert marked_reason is None
    assert unmarked_reason == "this home is not an observability station"


@pytest.mark.parametrize(
    ("environ", "allowed"),
    [({"MEIVA_TELEMETRY_OTLP_ENDPOINT": "http://collector.invalid:4318"}, True), ({}, False)],
)
def test_the_hosts_environment_decides_whether_the_collector_override_is_explicit(
    tmp_path: Path,
    set_machine_identity: MachineIdentitySetter,
    environ: dict[str, str],
    allowed: bool,
) -> None:
    machine = set_machine_identity(role="gateway")
    collector = _service(tmp_path, "otel-collector")

    reason = spec.gate_reason(
        collector,
        settings=composition.gate_settings(),
        machine=machine,
        host=fake_host(environ=environ),
        home=tmp_path,
    )

    assert (reason is None) is allowed


def test_the_lgtm_backends_run_from_the_home_the_roster_is_built_for(tmp_path: Path) -> None:
    other = tmp_path / "another-home"
    other.mkdir()

    for name in BACKENDS:
        prefix = "exec " if name == "tempo" else ""
        assert _service(other, name).cmd == prefix + shlex.join(
            service_argv(other, name, LgtmSettings.from_fields(config.get_field))
        )


def test_the_protocol_probes_are_bound_to_the_home_the_roster_is_built_for(tmp_path: Path) -> None:
    other = tmp_path / "another-home"
    other.mkdir()

    for session in ("insights", "exec-host", "pty-sessions"):
        probe = _service(other, session).identity_probe
        assert isinstance(probe, partial) and probe.keywords["home"] == other


def test_the_roster_discovers_plugins_in_the_home_it_is_built_for(tmp_path: Path) -> None:
    other = tmp_path / "another-home"
    other.mkdir()

    composition.build_services(home=other)

    assert (other / "plugins").is_dir()


def test_the_collector_runs_on_a_marked_home_it_is_handed(
    tmp_path: Path, set_machine_identity: MachineIdentitySetter
) -> None:
    marked = tmp_path / "marked"
    marked.mkdir()
    (marked / "lgtm-host").touch()
    machine = set_machine_identity(role="gateway")

    reason = spec.gate_reason(
        _service(marked, "otel-collector"),
        settings=composition.gate_settings(),
        machine=machine,
        host=fake_host(),
        home=marked,
    )

    assert reason is None


def test_the_collector_runs_on_the_home_of_a_station_unit(
    tmp_path: Path, set_machine_identity: MachineIdentitySetter
) -> None:
    station = tmp_path / "station"
    station.mkdir()
    machine = set_machine_identity(role="gateway,observability-station")

    reason = spec.gate_reason(
        _service(station, "otel-collector"),
        settings=composition.gate_settings(),
        machine=machine,
        host=fake_host(),
        home=station,
    )

    assert reason is None


def test_runner_ignores_an_unused_tempo_intake_url(
    tmp_path: Path, set_machine_identity: MachineIdentitySetter
) -> None:
    machine = set_machine_identity(role="agent-runner")
    previous = config.get_field("telemetry_tempo_endpoint")
    config.set_field("telemetry_tempo_endpoint", "http://ignored.invalid:unused")
    try:
        declared = composition.build_services(home=tmp_path)
        active = spec.services_for_capabilities(
            frozenset({"agent-runner"}),
            settings=composition.gate_settings(),
            machine=machine,
            host=fake_host(),
            home=tmp_path,
        )
    finally:
        config.set_field("telemetry_tempo_endpoint", previous)

    assert any(service.session == "tempo" for service in declared)
    assert {"agent-host", "otel-collector"} <= {service.session for service in active}
    assert all(service.session != "tempo" for service in active)
