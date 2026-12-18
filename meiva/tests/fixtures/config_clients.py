# meiva:note
# Clients of a test root that holds a `ConfigBoot`: the SDK process clients (`process_clients`)
# whose readers answer from that configuration. Production SDK roots read no configuration; tests
# that still prepare one build their clients here.
from base.agents.context.clients import ClientSet
from base.config import ConfigBoot
from meiva.boot import ClientInputs, process_clients

__all__ = ["derived_clients"]


def derived_clients(config: ConfigBoot) -> ClientSet:
    inputs = ClientInputs(
        mcp_connect_timeout_seconds=lambda: config.view.sandbox.mcp_connect_timeout_seconds,
    )
    return process_clients(inputs=inputs)
