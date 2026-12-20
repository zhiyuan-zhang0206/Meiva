# meiva:link meiva_harness/agent/docs/mcp-daemon.md

from meiva.mcps.browser_port import BrowserFactory as BrowserFactory
from meiva.mcps.browser_port import BrowserRequest as BrowserRequest


def serve(*, browser_factory: BrowserFactory) -> None:
    from meiva_meta_harness.entrypoints.mcp_server import main

    main(browser_factory=browser_factory)
