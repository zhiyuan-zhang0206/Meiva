import argparse

import pytest

from meiva_meta_harness.desktop.sidecar_launch import (
    SidecarLaunch,
    add_launch_arguments,
    launch_argv,
    resolve_launch,
)


def test_the_flags_name_the_launch_facts() -> None:
    assert resolve_launch(name=" desk ") == SidecarLaunch("desk")


def test_a_blank_machine_name_is_refused() -> None:
    with pytest.raises(ValueError, match="machine-name"):
        _ = resolve_launch(name=" ")


def test_launch_argv_hands_on_the_machine_name() -> None:
    assert launch_argv(launch=SidecarLaunch("desk")) == ["--machine-name", "desk"]


def test_the_shared_launch_arguments_refuse_the_retired_collector_flag() -> None:
    parser = argparse.ArgumentParser()
    add_launch_arguments(parser)
    with pytest.raises(SystemExit):
        _ = parser.parse_args(["--machine-name", "desk", "--otlp-endpoint", "http://h:4318"])
