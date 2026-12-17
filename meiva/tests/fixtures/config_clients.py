# meiva:note
# Clients of a test root that holds a `ConfigBoot`: the SDK process clients (`process_clients`)
# whose readers answer from that configuration. Production SDK roots read no configuration; tests
# that still prepare one build their clients here.
from base.agents.context.clients import ClientSet
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.machine import MachineIdentityReader
from base.config import ConfigBoot
from meiva.boot import ClientInputs, process_clients

__all__ = ["derived_clients"]


def derived_clients(config: ConfigBoot, machine: MachineIdentityReader) -> ClientSet:
    inputs = ClientInputs(
        now=lambda: Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS).now(),
        otlp_enabled=lambda: config.view.observability.telemetry_otlp_enabled,
        otlp_endpoint=lambda: config.view.observability.telemetry_otlp_endpoint,
        mcp_connect_timeout_seconds=lambda: config.view.sandbox.mcp_connect_timeout_seconds,
    )
    return process_clients(inputs=inputs, machine=machine)
