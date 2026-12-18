from pathlib import Path

from base.native_process.loaded_commit import LoadedCommit
from services.desktop.browser import mcp_daemon as daemon
from services.desktop.sidecar_launch import resolve_launch


def test_entry_wires_the_launch_flags_and_captured_image(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[4]
    image = LoadedCommit(repo, None)
    home = tmp_path / "home"
    launch = resolve_launch(
        machine_name="browser-entry", otlp_endpoint="http://127.0.0.1:4319", environ={}
    )
    wiring = daemon.build_entry_wiring(
        env={"MEIVA_GATEWAY_URL": "http://gateway.test:8000"},
        image=image,
        home=home,
        launch=launch,
    )

    assert wiring.process_name == "browser-mcp"
    assert wiring.image is image
    assert wiring.process_home == home.resolve()
    assert wiring.machine.name() == "browser-entry"
    assert wiring.browser_cdp_port == 9222
    assert wiring.gateway_access.gateway_url == "http://gateway.test:8000"
    assert wiring.launch is launch
    assert wiring.clock.now().utcoffset() is not None


def test_the_cdp_port_comes_from_the_flag_not_the_environment() -> None:
    assert daemon.parse_args([]).cdp_port == 9222
    assert daemon.parse_args(["--cdp-port", "9444"]).cdp_port == 9444


def test_the_launch_flags_parse() -> None:
    args = daemon.parse_args(["--machine-name", "desk", "--otlp-endpoint", "http://h:4318"])
    assert (args.machine_name, args.otlp_endpoint) == ("desk", "http://h:4318")
    assert (daemon.parse_args([]).machine_name, daemon.parse_args([]).otlp_endpoint) == (None, None)
