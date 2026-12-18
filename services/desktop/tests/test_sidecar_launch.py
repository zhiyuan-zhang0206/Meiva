import pytest

from services.desktop.sidecar_launch import SidecarLaunch, launch_argv, resolve_launch


def test_the_flags_name_the_launch_facts() -> None:
    assert resolve_launch(machine_name=" desk ") == SidecarLaunch("desk")


def test_a_blank_machine_name_is_refused() -> None:
    with pytest.raises(ValueError, match="machine-name"):
        _ = resolve_launch(machine_name=" ")


def test_launch_argv_hands_on_only_what_was_given() -> None:
    assert launch_argv(machine_name=None) == []
    assert launch_argv(machine_name="desk") == ["--machine-name", "desk"]
