from pathlib import Path

from base.native_process.loaded_commit import LoadedCommit
from services.desktop.browser import mcp_daemon as daemon


def test_entry_wires_the_booted_environment_and_captured_image(tmp_path: Path) -> None:
    env = {
        "MEIVA_MACHINE_NAME": "browser-entry",
        "MEIVA_BROWSER_CDP_PORT": "9333",
        "MEIVA_GATEWAY_URL": "http://gateway.test:8000",
        "MEIVA_MCP_CONNECT_TIMEOUT_SECONDS": "17",
    }
    repo = Path(__file__).resolve().parents[4]
    image = LoadedCommit(repo, None)
    home = tmp_path / "home"
    wiring = daemon.build_entry_wiring(env=env, image=image, home=home)

    assert wiring.process_name == "browser-mcp"
    assert wiring.image is image
    assert wiring.process_home == home.resolve()
    assert wiring.machine.name() == "browser-entry"
    assert wiring.browser_cdp_port == 9333
    assert wiring.gateway_access.gateway_url == "http://gateway.test:8000"
    assert wiring.connect_timeout_seconds == 17.0
    assert wiring.clock.now().utcoffset() is not None


def test_a_cdp_port_flag_wins_over_the_environment(tmp_path: Path) -> None:
    wiring = daemon.build_entry_wiring(
        env={"MEIVA_BROWSER_CDP_PORT": "9333"},
        image=LoadedCommit(Path(__file__).resolve().parents[4], None),
        home=tmp_path,
        cdp_port_override=9444,
    )
    assert wiring.browser_cdp_port == 9444
