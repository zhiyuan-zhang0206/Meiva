import pytest

from base.telemetry.host_telemetry import DEFAULT_OTEL_ENDPOINT
from services.desktop.sidecar_launch import SidecarLaunch, launch_argv, resolve_launch

_UNIT_ENV = {
    "MEIVA_MACHINE_NAME": "from-unit",
    "MEIVA_TELEMETRY_OTLP_ENDPOINT": "http://127.0.0.1:4319",
}


def test_the_flags_win_over_a_pre_flag_units_environment() -> None:
    launch = resolve_launch(
        machine_name="desk", otlp_endpoint="http://127.0.0.1:4318", environ=_UNIT_ENV
    )
    assert launch == SidecarLaunch("desk", "http://127.0.0.1:4318", otlp_endpoint_explicit=True)


def test_a_unit_rendered_before_the_flags_still_names_the_facts() -> None:
    launch = resolve_launch(machine_name=None, otlp_endpoint=None, environ=_UNIT_ENV)
    assert launch == SidecarLaunch(
        "from-unit", "http://127.0.0.1:4319", otlp_endpoint_explicit=True
    )


def test_a_launcher_that_names_nothing_gets_no_machine_and_the_default_collector() -> None:
    launch = resolve_launch(machine_name=None, otlp_endpoint=None, environ={})
    assert launch == SidecarLaunch("", DEFAULT_OTEL_ENDPOINT, otlp_endpoint_explicit=False)


@pytest.mark.parametrize("endpoint", ["", "127.0.0.1:4318", "grpc://h:4317"])
def test_an_endpoint_that_is_not_an_http_url_is_refused(endpoint: str) -> None:
    with pytest.raises(ValueError, match="http"):
        _ = resolve_launch(machine_name=None, otlp_endpoint=endpoint, environ={})


def test_launch_argv_hands_on_only_what_was_given() -> None:
    assert launch_argv(machine_name=None, otlp_endpoint=None) == []
    assert launch_argv(machine_name="desk", otlp_endpoint="http://h:4318") == [
        "--machine-name",
        "desk",
        "--otlp-endpoint",
        "http://h:4318",
    ]
