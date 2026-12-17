"""Explicit configuration and machine inputs for one CLI test invocation."""

import io
import os
import random
from pathlib import Path

import pytest

from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.config.tests.configuration import snapshot_process_config
from base.host.system.tests.fake_commands import fake_host
from base.paths import meiva_home, repo_root
from base.paths.tests.fake_scratch import FakeScratch
from base.sessions.tests.refuse_helper import refuse_helper
from cli.database.runtime import BootedEnvironment, CommandRuntime, Terminal, UserSession

__all__ = [
    "command_config_machine",
    "command_machine",
    "command_runtime",
    "inert_terminal",
    "set_env",
]


# meiva:note
# Set one value in a test invocation's environment, the mapping its commands read configuration
# from (`CommandRuntime.environment`). The fixture's environment already holds its mapping.
def set_env(runtime: CommandRuntime, name: str, value: str) -> None:
    values = runtime.environment.values
    if values is None:
        raise RuntimeError("the test runtime's environment is not booted")
    values[name] = value


# meiva:note
# A terminal with no person behind it: both streams are buffers the test owns, and neither is a
# tty, so a command that asks a person a question reads end of input and writes into the buffer
# the test holds.
def inert_terminal() -> Terminal:
    return Terminal(io.StringIO(), io.StringIO(), io.StringIO())


@pytest.fixture
def command_runtime(tmp_path: Path) -> CommandRuntime:
    """Own function-local config overlays and identity caches for this invocation.

    The host is inert: it finds no program and runs no command, so a test that reaches for the
    host must say what the host answers (`fake_host(...)`). Its `uid` is this process's real
    effective user, because a step that converges a private tree compares the files it just
    created against it — a canned id makes every test-created node look foreign-owned.
    The user's session is a zsh login
    with no terminal whose home is `tmp_path / "user"`, so a step that wires the user's account
    writes under the test's own directory. The terminal is three empty streams that are not
    ttys, so a command that asks a person a question finds nobody to answer.
    """
    config = snapshot_process_config()
    timers = ManualTimers()
    return CommandRuntime(
        config=config,
        environment=BootedEnvironment.of(os.environ, home=meiva_home()),
        pid=os.getppid(),
        home=meiva_home(),
        machine=ConfiguredMachineIdentity(config),
        helper=refuse_helper,
        host=fake_host(uid=os.geteuid()),
        session=UserSession(user_home=tmp_path / "user", login_shell="/bin/zsh", interactive=False),
        timers=timers,
        rng=seeded_rng(),
        secure_rng=random.SystemRandom(),
        clock=Clock(
            ClockConfig("UTC", None, message_timestamp_weekday=False),
            timers=timers,
            now=timers.now,
        ),
        checkout=repo_root(),
        terminal=inert_terminal(),
        scratch=FakeScratch(tmp_path / "scratch"),
    )


@pytest.fixture
def command_machine(command_runtime: CommandRuntime) -> ConfiguredMachineIdentity:
    """Borrow only the machine capability from this invocation's existing owner."""
    return command_runtime.machine


@pytest.fixture
def command_config_machine(
    command_runtime: CommandRuntime,
) -> tuple[ConfigBoot, ConfiguredMachineIdentity]:
    """Borrow both capabilities together from the same invocation owner."""
    return command_runtime.config, command_runtime.machine
