# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

import os

from base.clock import SYSTEM_TIMERS
from base.host.system.hostport import Host
from base.paths import meiva_home
from meiva.mcps.daemon_entry import BrowserRequest, serve
from services.desktop.browser.routing.boot import browser_routes
from services.desktop.browser.routing.session import RoutedBrowserSession
from services.desktop.browser.routing.ssh_browser import SshBrowser


def main() -> None:
    home = meiva_home()
    routes = browser_routes(home=home, timers=SYSTEM_TIMERS, host=Host.system(environ=os.environ))

    def browser_factory(request: BrowserRequest) -> RoutedBrowserSession:
        return RoutedBrowserSession(routes, local_request=request, ssh_browser_factory=SshBrowser)

    serve(browser_factory=browser_factory)


if __name__ == "__main__":
    main()
