"""Configuration, machine identity, helper and host access owned by one operator invocation."""

from __future__ import annotations

import argparse
import os
import random
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig, Timers
from base.clock.configuration import clock_config_from_general
from base.clock.ids import new_uuid
from base.cluster.machine.configured import ConfiguredMachineIdentity, MachineFields
from base.config import ConfigBoot
from base.host.boundary.options import attribute
from base.host.env.boot_actions import boot_process_environment
from base.host.permissions_helper.client import HelperFactory
from base.host.system.hostport import Host
from base.paths import repo_root
from base.paths.scratch import SYSTEM_SCRATCH, ScratchSpace
from base.sessions.helperproc import helper_for

__all__ = [
    "BootedEnvironment",
    "CommandRuntime",
    "OsRandom",
    "Terminal",
    "UserSession",
    "delivered_config",
    "runtime_of",
]


# meiva:note
# The type of the operating system's random generator, spelled once where this entry builds it so
# the owners that carry one (`CommandRuntime.secure_rng`, a converge context) do not name it.
OsRandom = random.SystemRandom


# meiva:note
# The invocation's random generator. Jitter and sampling are not secrets, so it is a plain
# `random.Random`, built once per command here and handed down through `CommandRuntime.rng`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


# meiva:note
# The invoking user's session, read once where the operator's command is composed.
#
# A step that wires the user's account (the `~/.local/bin` link, the shell rc file) or
# asks a person something reads these values, so a test hands in the session it wants.
@dataclass(frozen=True)
class UserSession:
    user_home: Path
    # meiva:note
    # The login shell path (`$SHELL`); empty when the session names none.
    login_shell: str
    # meiva:note
    # Whether a human is at the terminal: both stdin and stdout are TTYs. Watchdog respawns
    # and rollout-driven starts have none.
    interactive: bool

    # meiva:note
    # This process's session; `CommandRuntime.create` calls it once per invocation.
    @classmethod
    def current(cls) -> UserSession:
        return cls(
            user_home=Path.home(),
            login_shell=os.environ.get("SHELL", ""),
            interactive=bool(
                sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty()
            ),
        )


# meiva:note
# The three streams a person sits at. A command that asks for a typed confirmation needs them as
# values: only a terminal on both ends can answer it.
@dataclass(frozen=True)
class Terminal:
    stdin: TextIO
    stdout: TextIO
    stderr: TextIO

    @property
    def interactive(self) -> bool:
        return self.stdin.isatty() and self.stdout.isatty()

    # meiva:note
    # This process's streams; `CommandRuntime.create` calls it once per invocation.
    @classmethod
    def current(cls) -> Terminal:
        return cls(sys.stdin, sys.stdout, sys.stderr)


# meiva:note
# The configuration owner with this process's startup delivery captured, once.
#
# An owner that was not prepared yet captures the delivery the process already made at startup
# instead of delivering it a second time (a second gateway fetch on a pure runner); a prepared
# owner already holds it. A command that hands its owner to code that reads configuration calls
# this at the verb's door.
def delivered_config(config: ConfigBoot) -> ConfigBoot:
    if not config.prepared:
        config.read_process_environment()
    return config


# meiva:note
# This invocation's environment, booted for its home at the first ask and kept: the home's `.env`
# loaded under the env-authority pass (`boot_process_environment`). A command that reads no
# configuration never asks, so `create` stays free of configuration reads; a test hands in a
# `BootedEnvironment.of(values)` that already holds the mapping it wants.
@dataclass
class BootedEnvironment:
    home: Path
    values: dict[str, str] | None = field(default=None, repr=False)

    @classmethod
    def of(cls, values: Mapping[str, str], *, home: Path) -> BootedEnvironment:
        return cls(home, dict(values))

    def __call__(self) -> Mapping[str, str]:
        if self.values is None:
            self.values = boot_process_environment(self.home)
        return self.values


@dataclass(frozen=True)
class CommandRuntime:
    """Keep one lazy identity through dispatch and embedded lifecycle legs."""

    # meiva:note
    # The configuration owner the extension commands still read; the other commands read
    # `environment`. It goes with the extension commands' move.
    config: ConfigBoot
    environment: BootedEnvironment
    # meiva:note
    # This process's id, read once where the command is composed; the lifecycle lock and journal
    # name their holder by it.
    pid: int
    # meiva:note
    # The home this invocation operates, resolved once by the entry (`cli.main`), which reads the
    # same value for the init/start site and creates the directory: the runtime only holds it, so
    # nothing below the entry names the home a second way.
    home: Path
    machine: ConfiguredMachineIdentity
    # meiva:note
    # The permissions-helper factory, or None on a platform that has no helper (Linux). None is
    # only ever the answer to "does this platform have a helper": no setting, environment
    # variable or flag produces it on macOS, where the helper is mandatory.
    helper: HelperFactory | None
    host: Host
    session: UserSession
    timers: Timers
    # meiva:note
    # The one random generator of this invocation. Jitter and sampling that no secret rides on
    # draw from it (`random.Random`, not `SystemRandom`); a command hands it down to the owners it
    # builds and never makes a second one.
    rng: random.Random
    # meiva:note
    # The operating system's random generator, for the draws a secret rides on -- the key that
    # signs the permissions helper, the write generation's role passwords and API tokens, the
    # pooler admin password, and the session/ticket identifiers: `rng` is statistical and must
    # never mint any of them. A command hands it to the owner that draws and never makes a second
    # one.
    secure_rng: OsRandom
    # meiva:note
    # The wall clock of this invocation, over the same `timers`. A command asks it for the instant it
    # stamps or compares with (`clock.now()`, UTC) and passes that value down; the real one carries
    # the UTC zone because an instant has none to choose, and a command that formats times for a
    # person asks `zone`.
    clock: Clock
    # meiva:note
    # The checkout whose code runs this invocation (`base.paths.repo_root`), chosen here with the
    # other process facts. The entry's checkout gate has already accepted it for `home`.
    checkout: Path
    terminal: Terminal
    # meiva:note
    # The temporary space of this invocation: every command that mints a directory for one call
    # (a fleet update's throwaway home, an extension
    # clone's parent) takes it here and passes it down, so no command reads where the host keeps
    # temporary space and a test can hand in a `FakeScratch` over its own directory.
    scratch: ScratchSpace
    suppress_local_otlp: bool = False

    # meiva:note
    # The host as it answers once the configuration has been read: its environment is the booted
    # environment, `.env` included. `host` is built before any configuration read and keeps the
    # environment the process started with, so a decision an `.env` entry can change (the
    # observability collector's explicit endpoint) asks this host.
    def host_after_config(self) -> Host:
        return replace(self.host, environ=self.environment())

    # meiva:note
    # The OTLP export posture this invocation's event writer exports under. Read when an export is
    # attempted, not when the command is dispatched: a verb that emits nothing never asks, and a
    # lite verb keeps its promise not to read the configuration. This owner is the root for that
    # read (the process `settings`), so the command's writer takes the two answers as callables
    # instead of reaching for the process singleton itself. When the command itself tears down the
    # local `otel-collector` sidecar (`suppress_local_otlp`), loopback OTLP HTTP export is skipped
    # so exit drain does not block retrying a collector the command just stopped; the events the
    # command emits after that point are not stored anywhere (the collector is their only path to
    # Loki), and an explicit external `MEIVA_TELEMETRY_OTLP_ENDPOINT` still exports.
    def otlp_enabled(self) -> bool:
        from base.config.domains.observability.settings import ObservabilitySettings

        env = self.environment()
        if not ObservabilitySettings.from_environment(dict(env)).telemetry_otlp_enabled:
            return False
        if not self.suppress_local_otlp:
            return True
        from base.telemetry.observability import endpoint_override_is_explicit

        return endpoint_override_is_explicit("MEIVA_TELEMETRY_OTLP_ENDPOINT", env)

    def otlp_endpoint(self) -> str:
        from base.config.domains.observability.settings import ObservabilitySettings

        return ObservabilitySettings.from_environment(
            dict(self.environment())
        ).telemetry_otlp_endpoint

    # meiva:note
    # The zone a report for a person is formatted in: the timezone the configuration names when the
    # invocation names one (`MEIVA_TIMEZONE`), and None when it does not. It is the answer a command
    # used to get by building its own `Clock` from this same configuration, asked here so no command
    # names a zone of its own. Lazy on purpose: `create` promises not to read the configuration, and
    # a command that formats nothing never asks.
    #
    # Separate from `clock` on purpose: `clock.now()` is the instant (UTC, a fact), this is how a
    # person reads it (a configuration choice). Downstream `instant.astimezone(zone)` is the one
    # place the two meet.
    @property
    def zone(self) -> ZoneInfo | None:
        from base.config.domains.general import GeneralSettings

        env = self.environment()
        general = GeneralSettings.from_environment(dict(env))
        config = clock_config_from_general(general, timezone_set="MEIVA_TIMEZONE" in env)
        return Clock(config, timers=self.timers).zone()

    # meiva:note
    # A fresh identifier for one gateway request's idempotency key: the 32 lowercase hexadecimal
    # characters of a version 4 UUID drawn from `rng`, so the invocation has one entropy source
    # and a test that seeds `rng` fixes every key.
    def new_id(self) -> str:
        return new_uuid(self.rng).hex

    # meiva:note
    # Construct without reading configuration, identity or network inputs, but for the invoking
    # user's session and the process's terminal, which the process names once here. `home` is the
    # resolved home the entry settled on; it is neither created nor checked here.
    #
    # This is the one place the real permissions-helper factory, the real host, the real
    # timers and clock, the real user session, the real random generator, the real checkout and the
    # real terminal are chosen: the helper (for the host's platform) only builds a client and reads
    # the helper's port when a macOS code path asks for one, and the host only answers when a step
    # asks it to find or run something.
    @classmethod
    def create(cls, home: Path, *, suppress_local_otlp: bool = False) -> CommandRuntime:
        config = ConfigBoot()
        environment = BootedEnvironment(home)
        host = Host.system(environ=os.environ)
        return cls(
            config=config,
            environment=environment,
            pid=os.getpid(),
            home=home,
            machine=ConfiguredMachineIdentity(lambda: _general(environment)),
            helper=helper_for(host.platform, home=home, port=lambda: _helper_port(environment)),
            host=host,
            session=UserSession.current(),
            timers=SYSTEM_TIMERS,
            rng=_new_rng(),
            secure_rng=random.SystemRandom(),
            clock=Clock(
                ClockConfig("UTC", None, message_timestamp_weekday=False), timers=SYSTEM_TIMERS
            ),
            checkout=repo_root(),
            terminal=Terminal.current(),
            scratch=SYSTEM_SCRATCH,
            suppress_local_otlp=suppress_local_otlp,
        )


def _helper_port(environment: BootedEnvironment) -> int:
    from base.config.domains.services.settings import ServiceSettings

    return ServiceSettings.from_environment(dict(environment())).permissions_helper_port


def _general(environment: BootedEnvironment) -> MachineFields:
    from base.config.domains.general import GeneralSettings

    return GeneralSettings.from_environment(dict(environment()))


# meiva:note
# The runtime `cli.main` bound to the parsed command (`args.runtime`), as the class it is.
def runtime_of(args: argparse.Namespace) -> CommandRuntime:
    return attribute(args, "runtime", CommandRuntime)
