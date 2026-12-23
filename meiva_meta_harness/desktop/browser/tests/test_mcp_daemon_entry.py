from pathlib import Path

import pytest

from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.desktop.browser import mcp_daemon as daemon
from meiva_meta_harness.desktop.sidecar_launch import resolve_launch


def test_entry_wires_the_launch_flags_and_captured_image(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[4]
    image = LoadedCommit(repo, None)
    home = tmp_path / "home"
    launch = resolve_launch(name="browser-entry")
    wiring = daemon.build_entry_wiring(
        env={},
        image=image,
        home=home,
        launch=launch,
    )

    assert wiring.process_name == "browser-mcp"
    assert wiring.image is image
    assert wiring.process_home == home.resolve()
    assert wiring.host_identity.name() == "browser-entry"
    assert wiring.browser_cdp_port == 9222
    assert wiring.launch is launch
    assert wiring.clock.now().utcoffset() is not None


def test_the_cdp_port_comes_from_the_flag_not_the_environment() -> None:
    named = ["--machine-name", "desk"]
    assert daemon.parse_args(named).cdp_port == 9222
    assert daemon.parse_args([*named, "--cdp-port", "9444"]).cdp_port == 9444


def test_the_launch_flags_parse() -> None:
    args = daemon.parse_args(["--machine-name", "desk"])
    assert args.machine_name == "desk"


def test_the_retired_collector_flag_is_refused() -> None:
    with pytest.raises(SystemExit):
        _ = daemon.parse_args(["--machine-name", "desk", "--otlp-endpoint", "http://h:4318"])


def test_a_unit_without_a_machine_name_does_not_start() -> None:
    with pytest.raises(SystemExit):
        _ = daemon.parse_args([])
