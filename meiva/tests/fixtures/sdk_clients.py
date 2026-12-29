# meiva:note
# The SDK process clients a test root builds without a configuration boot.
from __future__ import annotations

from meiva.boot import ClientInputs, process_clients
from meiva.sdk_surface.context.process.model.clients import ClientSet

__all__ = ["default_clients"]


def default_clients() -> ClientSet:
    return process_clients(inputs=ClientInputs.launched())
