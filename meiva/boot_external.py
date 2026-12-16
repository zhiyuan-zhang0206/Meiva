# meiva:note
# Booting an external process is the same work whoever borrowed the identity: read the launch
# environment, resolve the machine, build the database factory, and (only when nothing is bound
# yet) own a client set. The clock comes from here too because an independent attachment has no
# process clock to inherit. The takeover and the harness differ in *what proves the identity*;
# they must not differ in how the process around it is built, or a fix to one boot path silently
# misses the other. This module owns that half; the SDK process bootstrap it builds on stays in
# `meiva/boot.py`.
# meiva:link meiva/docs/boot-contracts.md
# meiva:link base/agents/context/external_attachment/README.md

from __future__ import annotations

import os
import random
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import assert_never

from base.agents.context import BusFactory, MeivaContext, deferred_event_bus
from base.agents.context.clients import ClientSet, DatabaseFactory, DatabaseHandle
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.host.env.agent_env import (
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    MEIVA_HOME_ENV,
    host_sdk_socket_from,
)
from base.host.exit_codes import hard_exit
from base.log import guard_default_logging
from base.packages.plugins.loading import StateGate
from meiva.boot import clients_over, initialize_context
from meiva.sdk_surface import process_context


# meiva:note
# The cluster database an owned external attachment reads its agent's stored configuration from
# (`meiva/self/harness/attachment.py`). The SDK boot itself builds no database; this factory is the
# external-harness attachment's own until that path stops reading the cluster database.
def harness_database_factory(
    *, config: ConfigBoot, machine: MachineIdentityReader
) -> DatabaseFactory:
    from threading import Lock

    from base.native_process.code_version import CodeVersion

    version = CodeVersion(process_context.loaded_code_image())
    lock = Lock()

    gate: object = None

    def database() -> DatabaseHandle:
        nonlocal gate
        from base.cluster.dataplane.direct_url import ClusterDirectUrl
        from base.db import Database
        from base.db.code_version_gate import ProcessDbGate
        from base.db.config import db_config_from_boot
        from base.paths.home import resolve_meiva_home

        if not config.view.data_plane.db_url:
            raise RuntimeError(
                "MEIVA_DB_URL not set — SQL ops should not be called in container mode"
            )
        with lock:
            if not isinstance(gate, ProcessDbGate):
                gate = ProcessDbGate(version=version.get, process="unknown", end_process=hard_exit)
            process_gate = gate
        return Database(
            db_config_from_boot(config),
            gate=process_gate,
            direct_url=ClusterDirectUrl(machine.host, home=resolve_meiva_home()),
        )

    return database


# meiva:note
# What an external process needs before it can act as an agent, when it borrows a bound context:
# the machine and the database factory of that context. The configuration, the clients and the
# clock stay the context's own, so this boot holds none of them.
@dataclass(frozen=True, slots=True)
class BorrowedBoot:
    machine: MachineIdentityReader
    database: DatabaseFactory


# meiva:note
# What an external process needs before it can act as an agent, when nothing is bound yet and it
# owns its roots: the prepared configuration, the machine, the database factory the clients share,
# the clients themselves, the clock an independent attachment has no process clock to inherit, the
# two homes it reads once (the account's and the Meiva home), the environment it was launched
# with, the operating system's random generator and the factory of the event bus over its
# configuration. An attachment is a separate process whose identifiers must stay unique across the
# processes of one agent, so it draws from the system generator rather than a seeded-at-start one.
@dataclass(frozen=True, slots=True)
class OwnedBoot:
    config: ConfigBoot
    machine: ConfiguredMachineIdentity
    database: DatabaseFactory
    clients: ClientSet
    clock: Clock
    user_home: Path
    meiva_home: Path
    # meiva:note
    # Not printed: this is the process environment an attachment was launched with, values and
    # all. Its sibling `MeivaContext.environ` prints as a key count for the same reason.
    environ: Mapping[str, str] = field(repr=False)
    rng: random.SystemRandom
    bus_factory: BusFactory

    # meiva:note
    # The context an independent attachment binds before it has any: the owned clients, the clock,
    # the machine, the homes, the environment this process was launched with, the random generator
    # and the lazily built event bus of this boot.
    def new_context(self) -> MeivaContext:
        clock = self.clock
        return MeivaContext(
            clients=self.clients,
            clock_factory=lambda: clock,
            bus_factory=self.bus_factory,
            machine=self.machine,
            user_home=self.user_home,
            meiva_home=self.meiva_home,
            environ=self.environ,
            rng=self.rng,
        )


type ExternalBoot = BorrowedBoot | OwnedBoot


def node_home_from_environ(environ: Mapping[str, str]) -> Path | None:
    raw_home = environ.get(MEIVA_HOME_ENV)
    if raw_home:
        return Path(raw_home).expanduser()
    raw_host = host_sdk_socket_from(environ)
    if not raw_host:
        return None
    host_sock = Path(raw_host).expanduser()
    return host_sock.parent.parent if host_sock.parent.name == "run" else host_sock.parent


def desktop_mcp_socket_from_environ(server: str, environ: Mapping[str, str]) -> Path | None:
    from base.paths import chrome_mcp_socket_candidates, computer_mcp_socket

    if server == "chrome":
        if explicit := environ.get(CHROME_MCP_SOCKET_ENV):
            return Path(explicit).expanduser()
        home = node_home_from_environ(environ)
        if home is None:
            return None
        matches = chrome_mcp_socket_candidates(home)
        return matches[0] if matches else None
    if server == "computer_use":
        if explicit := environ.get(COMPUTER_MCP_SOCKET_ENV):
            return Path(explicit).expanduser()
        home = node_home_from_environ(environ)
        if home is None:
            return None
        candidate = computer_mcp_socket(home)
        return candidate if candidate.exists() else None
    return None


def borrow_external_process(bound: MeivaContext) -> BorrowedBoot:
    guard_default_logging()
    return BorrowedBoot(machine=bound.require_machine(), database=bound.clients.database)


def own_external_process(config: ConfigBoot) -> OwnedBoot:
    guard_default_logging()
    if not config.prepared:
        config.read_process_environment()
    from base.paths.home import resolve_meiva_home

    machine = ConfiguredMachineIdentity(config)
    database = harness_database_factory(config=config, machine=machine)
    rng = random.SystemRandom()
    return OwnedBoot(
        config=config,
        machine=machine,
        database=database,
        clients=clients_over(config, machine, database),
        clock=Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS),
        user_home=Path.home(),
        meiva_home=resolve_meiva_home(),
        environ=os.environ,
        rng=rng,
        bus_factory=deferred_event_bus(config, rng=rng, timers=SYSTEM_TIMERS),
    )


# meiva:note
# Bring up the plugin surface of an external process around its attachment: an owned boot hands
# the load its configuration and clients, a borrowed one leaves both to the context it borrows.
def initialize_external(
    context: MeivaContext, boot: ExternalBoot, *, validate_state: StateGate | None
) -> None:
    match boot:
        case OwnedBoot():
            initialize_context(
                context,
                surface=False,
                config=boot.config,
                clients=boot.clients,
                validate_state=validate_state,
            )
        case BorrowedBoot():
            initialize_context(
                context,
                surface=False,
                config=None,
                clients=None,
                validate_state=validate_state,
            )
        case _:
            assert_never(boot)
