# meiva:note
# A real Execution Host for tests: `python -m meiva_exec`, spawned by its real supervisor as a
# child of the test process, with one agent attached. A test that runs code through the exec
# node or the submitter gets its children from here, as the host's native agents do.

import itertools
import os
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from agent.graph.exec._child_boundary import ParentFacts
from agent.graph.exec.process import ExecHostProcess
from base.clock.tests.seeded_rng import seeded_rng
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_exec.supervisor import (
    AgentExecLink,
    ExecHostLaunch,
    ExecHostSupervisor,
    Registrar,
    SupervisorPorts,
    running_exec_host,
)

from .process_inputs import live_parent_facts

TEST_AGENT = "exec-test-agent"
_SEEDS = itertools.count()


@dataclass(frozen=True)
class LiveExecHost:
    supervisor: ExecHostSupervisor
    link: AgentExecLink

    def process(self, parent: ParentFacts | None = None) -> ExecHostProcess:
        return ExecHostProcess(parent or live_parent_facts(), seeded_rng(next(_SEEDS)), self.link)


@asynccontextmanager
async def live_exec_host(
    *, registrar: Registrar | None = None, agent: str = TEST_AGENT
) -> AsyncGenerator[LiveExecHost]:
    launch = ExecHostLaunch(sys.executable, dict(os.environ), Path.cwd())
    ports = SupervisorPorts(SYSTEM_PROCESS_CONTROL, time.monotonic)
    async with running_exec_host(launch, ports) as supervisor:
        yield LiveExecHost(supervisor, await supervisor.attach(agent, registrar))


@asynccontextmanager
async def live_exec_process(parent: ParentFacts | None = None) -> AsyncGenerator[ExecHostProcess]:
    async with live_exec_host() as host:
        yield host.process(parent)


# meiva:note
# The exec process a node test runs its code on: a real Execution Host for the test's duration.
@pytest.fixture
async def exec_process() -> AsyncGenerator[ExecHostProcess]:
    async with live_exec_process() as process:
        yield process
