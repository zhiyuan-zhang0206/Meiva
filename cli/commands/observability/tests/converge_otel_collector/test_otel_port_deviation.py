# meiva:note
# The collector render reaches a remote observability station on the configured station port,
# `MEIVA_OBSERVABILITY_OTLP_PORT`, never on this unit's own receiver port. It reads no station
# advertisement: the `machine_units` lookup retired with the cluster database. A pure runner never
# addresses the station: it relays to its gateway.

from __future__ import annotations

import pytest

from cli.commands.observability import otel_collector as oc
from cli.commands.observability.tests.converge_otel_collector.collector_harness import (
    GATEWAY,
    GATEWAY_INGRESS,
    RUNNER,
    CollectorUnit,
    value_at,
)
from cli.commands.observability.tests.converge_otel_collector.collector_harness import (
    collector_unit as collector_unit,
)
from cli.commands.observability.tests.observability_inputs import observability
from cli.database.tests.command_inputs import command_runtime as command_runtime


@pytest.mark.parametrize("station_port", [4318, 4325])
def test_the_remote_station_is_dialed_on_the_configured_station_port(
    station_port: int, collector_unit: CollectorUnit
) -> None:
    values = observability(
        telemetry_otlp_port=4319,
        otel_collector_metrics_port=8889,
        observability_otlp_port=station_port,
        observability_url="http://10.0.0.46",
    )

    config = collector_unit.render(GATEWAY, observability=values)

    endpoint = f"http://10.0.0.46:{station_port}"
    for name in ("tempo", "loki", "prometheus"):
        assert value_at(config, "exporters", f"otlphttp/{name}", "endpoint") == endpoint
    assert value_at(config, "receivers", "otlp", "protocols", "http", "endpoint") == (
        "127.0.0.1:4319"
    )
    assert oc.lgtm_fanout_bases(values, remote=True) == (endpoint, endpoint)
    assert oc.station_otel_ingress_endpoint(values) == endpoint


def test_runner_does_not_address_the_station(collector_unit: CollectorUnit) -> None:
    config = collector_unit.render(
        RUNNER,
        observability=observability(
            observability_url="http://10.0.0.46", gateway_otlp_endpoint=GATEWAY_INGRESS
        ),
    )

    assert value_at(config, "exporters", "otlphttp/tempo", "endpoint") == GATEWAY_INGRESS
