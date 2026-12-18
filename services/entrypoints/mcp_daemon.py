# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from base.clock import SYSTEM_TIMERS
from base.host.env.boot_actions import boot_process_environment
from base.host.system.hostport import Host
from base.paths import meiva_home
from meiva.mcps.daemon_entry import BrowserRequest, serve
from services.desktop.browser.routing.boot import browser_routes
from services.desktop.browser.routing.session import RoutedBrowserSession


def main() -> None:
    home = meiva_home()
    env = boot_process_environment(home)
    routes = browser_routes(
        env,
        home=home,
        machine_name=env.get("MEIVA_MACHINE_NAME"),
        timers=SYSTEM_TIMERS,
        host=Host.system(environ=env),
    )

    def browser_factory(request: BrowserRequest) -> RoutedBrowserSession:
        return RoutedBrowserSession(routes, local_request=request)

    serve(browser_factory=browser_factory)


if __name__ == "__main__":
    main()
