"""Contract: an exec child of the Execution Host reaches the host SDK as its agent once the host
registers it, through the host SDK's unchanged ancestry check (child -> meiva_exec -> host)."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import AsyncExitStack
from dataclasses import replace
from functools import partial
from pathlib import Path

from agent.execution.tests.launch import EXEC_TEST_SETTINGS
from agent.graph.exec.process import ExecDone, ExecResult
from agent.graph.exec.tests.exec_host import LiveExecHost, live_exec_host
from agent.graph.exec.tests.process_inputs import real_parent
from base.agents.context import MeivaContext
from base.cluster.authority.peer_contract.tests.signing import AGENT
from base.config.tests.configuration import defaults, fixture_slices
from meiva.tests.fixtures.pin_agent import exec_context
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_runtime.tests.host_fixture import (
    fixture_host,
)

_IDENTITY = (
    "import os\n"
    "from pathlib import Path\n"
    "from base.agents.incarnation.host_sdk import HostSDKClient, HostSDKError\n"
    "from base.host.env.agent_env import HOST_SDK_SOCKET_ENV\n"
    "try:\n"
    "    print(HostSDKClient(Path(os.environ[HOST_SDK_SOCKET_ENV])).identity().agent)\n"
    "except HostSDKError as error:\n"
    "    print('refused:', error)\n"
)


def _context() -> MeivaContext:
    return replace(exec_context(424242), agent=fixture_slices(default_reader=defaults()))


async def _identity(host: LiveExecHost, socket: Path) -> ExecResult:
    process = host.process(replace(real_parent(), host_sdk_socket=socket))
    result, _payload = await process.run(
        _IDENTITY, _context(), asyncio.Event(), state={}, settings=EXEC_TEST_SETTINGS
    )
    return result


async def test_an_exec_child_calls_the_host_sdk_as_its_agent_only_when_registered(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = fixture_host(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))

        async with live_exec_host(
            agent=str(AGENT), registrar=partial(sdk.register_native_child, AGENT, home)
        ) as host:
            registered = await _identity(host, path)
        async with live_exec_host(agent=str(AGENT)) as host:
            unregistered = await _identity(host, path)

    assert isinstance(registered, ExecDone)
    assert registered.output.strip() == str(AGENT)
    assert isinstance(unregistered, ExecDone)
    assert unregistered.output.startswith("refused:")
