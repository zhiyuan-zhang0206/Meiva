"""Explicit configuration and machine inputs for one CLI test invocation."""

import io
import os
import random
from pathlib import Path

import pytest

from base.clock import Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.configured_machine import ConfiguredMachineIdentity
from base.paths import meiva_home, repo_root
from base.paths.tests.fake_scratch import FakeScratch
from meiva_meta_harness.cli.database.host_node import HostNodeFields
from meiva_meta_harness.cli.database.runtime import CommandRuntime, Terminal, UserSession
from meiva_meta_harness.desktop.permissions_helper.tests.refuse_helper import refuse_helper
from meiva_meta_harness.host.system.tests.fake_commands import fake_host

__all__ = [
    "command_machine",
    "command_runtime",
    "inert_terminal",
]


# meiva:note
# A terminal with no person behind it: both streams are buffers the test owns, and neither is a
# tty, so a command that asks a person a question reads end of input and writes into the buffer
# the test holds.
def inert_terminal() -> Terminal:
    return Terminal(io.StringIO(), io.StringIO(), io.StringIO())


@pytest.fixture
def command_runtime(tmp_path: Path) -> CommandRuntime:
    """Own function-local identity caches for this invocation.

    The host is inert: it finds no program and runs no command, so a test that reaches for the
    host must say what the host answers (`fake_host(...)`). Its `uid` is this process's real
    effective user, because a step that converges a private tree compares the files it just
    created against it — a canned id makes every test-created node look foreign-owned.
    The user's session is a zsh login
    with no terminal whose home is `tmp_path / "user"`, so a step that wires the user's account
    writes under the test's own directory. The terminal is three empty streams that are not
    ttys, so a command that asks a person a question finds nobody to answer.
    """
    timers = ManualTimers()
    return CommandRuntime(
        pid=os.getppid(),
        home=meiva_home(),
        host_identity=ConfiguredMachineIdentity(
            HostNodeFields(machine_name=os.environ["MEIVA_MACHINE_NAME"])
        ),
        helper=refuse_helper,
        host=fake_host(uid=os.geteuid()),
        session=UserSession(user_home=tmp_path / "user", login_shell="/bin/zsh", interactive=False),
        timers=timers,
        rng=seeded_rng(),
        secure_rng=random.SystemRandom(),
        clock=Clock(
            ClockConfig("UTC", None),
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
    return command_runtime.host_identity
