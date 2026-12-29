# meiva:note
# What every Agent is told about the browser, whichever way its Chrome tools are mounted.
# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations


def shared_chrome_rule(tools: str) -> str:
    """The rule, naming the Chrome tools as the reader's harness lists them."""
    return (
        f"When you need a browser, use Meiva's `{tools}` tools: one shared Chrome, already signed "
        "in. Use a headless browser only for isolated, signed-out or test pages. Never open "
        "another browser window or connect to a debugging port."
    )
