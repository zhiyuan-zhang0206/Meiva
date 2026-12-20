from pathlib import Path

from base.clock.tests.fakes import system_clock
from base.host.env.port_table import FIXED_PORTS
from base.paths import chrome_mcp_socket
from meiva_meta_harness.desktop.browser.routing.boot import browser_routes
from meiva_meta_harness.host.system.tests.fake_commands import fake_host


def test_headless_local_chrome_follows_the_fixed_port_socket(tmp_path: Path) -> None:
    routes = browser_routes(home=tmp_path, timers=system_clock(), host=fake_host())
    assert routes.home == tmp_path.resolve()
    assert not routes.local_available()
    socket = chrome_mcp_socket(tmp_path.resolve(), FIXED_PORTS["browser"])
    socket.parent.mkdir(parents=True, exist_ok=True)
    socket.touch()
    assert routes.local_available()


def test_a_display_makes_local_chrome_available(tmp_path: Path) -> None:
    host = fake_host(environ={"DISPLAY": ":0"})
    assert browser_routes(home=tmp_path, timers=system_clock(), host=host).local_available()
