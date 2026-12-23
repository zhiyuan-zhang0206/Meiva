# meiva:note
# The SDK process clients a test root builds without a configuration boot.
from __future__ import annotations

from collections.abc import Callable

from meiva.boot import ClientInputs, process_clients
from meiva.support.context.clients import ClientSet

__all__ = ["clients_with_timeout", "default_clients"]


def default_clients() -> ClientSet:
    return process_clients(inputs=ClientInputs.launched())


def clients_with_timeout(timeout: float | Callable[[], float]) -> ClientSet:
    read = timeout if callable(timeout) else lambda: timeout
    return process_clients(inputs=ClientInputs(mcp_connect_timeout_seconds=read))
