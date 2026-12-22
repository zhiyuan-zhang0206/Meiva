# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

import os

from base.clock import SYSTEM_TIMERS
from base.host.env.process_lifecycle import ProcessKind, SidecarKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.system.hostport import Host
from base.paths.home import user_home
from meiva_meta_harness.desktop.browser.routing.boot import browser_routes
from meiva_meta_harness.desktop.browser.routing.session import RoutedBrowserSession
from meiva_meta_harness.desktop.browser.routing.ssh_browser import SshBrowser
from meiva_meta_harness.entrypoints.mcp_server_entry import BrowserRequest, serve


def main() -> None:
    homes = ProcessHomes.from_environment(os.environ, user_home=user_home())
    env = process_environment(
        ProcessKind.SIDECAR, environ=os.environ, homes=homes, sidecar=SidecarKind.MCP_DAEMON
    )
    routes = browser_routes(
        home=homes.meiva_home, timers=SYSTEM_TIMERS, host=Host.system(environ=env)
    )

    def browser_factory(request: BrowserRequest) -> RoutedBrowserSession:
        return RoutedBrowserSession(routes, local_request=request, ssh_browser_factory=SshBrowser)

    serve(browser_factory=browser_factory)


if __name__ == "__main__":
    main()
