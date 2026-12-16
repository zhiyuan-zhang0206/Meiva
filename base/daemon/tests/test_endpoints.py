from __future__ import annotations

from pathlib import Path

import pytest

from base.config import ConfigBoot, get_field
from base.daemon.endpoints import ServiceEndpoint, ServiceEndpoints
from base.host.env.health_ports import health_port
from base.host.env.registry import health_port_env_aliases
from base.paths import meiva_home, run_dir


def test_every_health_daemon_has_an_endpoint_from_its_setting_and_the_run_dir() -> None:
    home = meiva_home()
    table = ServiceEndpoints.from_fields(get_field, runtime=run_dir(home))
    assert {e.name for e in table} == set(health_port_env_aliases())
    for endpoint in table:
        assert endpoint.health_port == int(str(get_field(f"{endpoint.name}_health_port")))
        assert endpoint.pidfile == run_dir(home) / f"{endpoint.name}.pid"


def test_a_port_override_reaches_the_row_and_only_that_row(tmp_path: Path) -> None:
    config = ConfigBoot()
    config.read_process_environment()
    before = ServiceEndpoints.from_boot(config, runtime=tmp_path)
    config.view.services.memory_indexer_health_port = 18765
    after = ServiceEndpoints.from_boot(config, runtime=tmp_path)
    assert after.of("memory_indexer").health_port == 18765
    assert after.of("agent_host") == before.of("agent_host")


def test_the_table_does_not_follow_later_changes(tmp_path: Path) -> None:
    config = ConfigBoot()
    config.read_process_environment()
    table = ServiceEndpoints.from_boot(config, runtime=tmp_path)
    port = table.of("memory_indexer").health_port
    config.view.services.memory_indexer_health_port = port + 1
    assert table.of("memory_indexer").health_port == port


def test_the_pidfile_lives_under_the_homes_run_directory(
    tmp_path: Path,
) -> None:
    config = ConfigBoot()
    config.read_process_environment()
    assert (
        ServiceEndpoints.from_boot(config, runtime=tmp_path / "run").of("memory_indexer").pidfile
        == tmp_path / "run" / "memory_indexer.pid"
    )


def test_a_healthz_url_names_the_host_the_caller_reaches_it_from() -> None:
    endpoint = ServiceEndpoint("x", 8123, Path("/run/x.pid"))
    assert endpoint.healthz_url() == "http://127.0.0.1:8123/healthz"
    assert endpoint.healthz_url("localhost") == "http://localhost:8123/healthz"


def test_an_unregistered_daemon_is_a_key_error() -> None:
    with pytest.raises(KeyError):
        ServiceEndpoints.from_fields(get_field, runtime=Path("/run")).of("no_such_daemon")


def test_boot_tables_use_only_their_owner_and_follow_live_fields_on_rebuild(
    tmp_path: Path,
) -> None:
    first, second = ConfigBoot(), ConfigBoot()
    first.read_process_environment()
    second.read_process_environment()
    ambient_port = (
        ServiceEndpoints.from_fields(get_field, runtime=tmp_path).of("memory_indexer").health_port
    )
    first_port = 18761 if ambient_port != 18761 else 18765
    second_port = 18762 if ambient_port != 18762 else 18766
    first.view.services.memory_indexer_health_port = first_port
    second.view.services.memory_indexer_health_port = second_port
    before = ServiceEndpoints.from_boot(first, runtime=tmp_path / "first")
    other = ServiceEndpoints.from_boot(second, runtime=tmp_path / "second")
    assert before.of("memory_indexer").health_port == first_port
    assert other.of("memory_indexer").health_port == second_port
    assert before.of("memory_indexer").pidfile == tmp_path / "first" / "memory_indexer.pid"
    assert other.of("memory_indexer").pidfile == tmp_path / "second" / "memory_indexer.pid"
    first.view.services.memory_indexer_health_port = 18764
    after = ServiceEndpoints.from_boot(first, runtime=tmp_path / "first")
    assert before.of("memory_indexer").health_port == first_port
    assert after.of("memory_indexer").health_port == 18764
    assert ServiceEndpoints.from_boot(second, runtime=tmp_path / "second") == other
    with pytest.raises(KeyError):
        after.of("no_such_daemon")


def test_a_registered_port_propagates_its_owner_failure() -> None:
    failure = ValueError("invalid owner port")

    def rejected_field(name: str) -> int | None:
        assert name == "memory_indexer_health_port"
        raise failure

    with pytest.raises(ValueError) as raised:
        health_port("memory_indexer", read_field=rejected_field)
    assert raised.value is failure
