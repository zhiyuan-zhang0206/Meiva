import pytest

from base.telemetry.host_telemetry import DEFAULT_OTEL_ENDPOINT
from services.desktop.sidecar_launch import SidecarLaunch, launch_argv, resolve_launch


def test_the_flags_name_the_launch_facts() -> None:
    launch = resolve_launch(machine_name=" desk ", otlp_endpoint="http://127.0.0.1:4319")
    assert launch == SidecarLaunch("desk", "http://127.0.0.1:4319", otlp_endpoint_explicit=True)


def test_an_unnamed_collector_is_the_default_and_not_explicit() -> None:
    launch = resolve_launch(machine_name="desk", otlp_endpoint=None)
    assert launch == SidecarLaunch("desk", DEFAULT_OTEL_ENDPOINT, otlp_endpoint_explicit=False)


def test_a_blank_machine_name_is_refused() -> None:
    with pytest.raises(ValueError, match="machine-name"):
        _ = resolve_launch(machine_name=" ", otlp_endpoint=None)


@pytest.mark.parametrize("endpoint", ["", "127.0.0.1:4318", "grpc://h:4317"])
def test_an_endpoint_that_is_not_an_http_url_is_refused(endpoint: str) -> None:
    with pytest.raises(ValueError, match="http"):
        _ = resolve_launch(machine_name="desk", otlp_endpoint=endpoint)


def test_launch_argv_hands_on_only_what_was_given() -> None:
    assert launch_argv(machine_name=None, otlp_endpoint=None) == []
    assert launch_argv(machine_name="desk", otlp_endpoint="http://h:4318") == [
        "--machine-name",
        "desk",
        "--otlp-endpoint",
        "http://h:4318",
    ]
