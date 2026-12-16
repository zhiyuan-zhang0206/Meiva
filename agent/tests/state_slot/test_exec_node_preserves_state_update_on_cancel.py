# meiva:note
# State slot case: a cancel still merges the plugin's state update into the exec command.

from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

from agent.graph.exec.node import exec_node_impl
from agent.graph.exec.process import SubprocessExecProcess
from agent.graph.exec.tests.process_inputs import live_parent_facts
from agent.graph.interrupt.tests.native_stops import ScriptedStops
from agent.state import BaseAgentState
from agent.tests.test_state_slot import ai_message_with_code, make_runtime_and_config
from agent.tests.test_state_slot import reset_state_slot as reset_state_slot
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db.code_version_gate import ProcessDbGate
from base.native_process.turn_identity import HostedTurnResources
from meiva.sdk_surface import process_context
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources

_TID = 7


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


# meiva:note
# In the cancel path, the state_update written by the plugin before the cancel still merges into
# Command. The cancel is a stop the host's stop authority hands the watcher, queued only after the exec code has
# provably started: a marker file the code writes after its state_update (subprocess boot,
# `import meiva` plus plugins, takes about 1-2s, so a fixed short delay would race it on CI).
# The plugin first writes its state update, proves it ran, then sleeps long enough to be cancelled.
async def test_exec_node_preserves_state_update_on_cancel(
    tmp_path: Path,
    hosted_resources: HostedTurnResources,
    *,
    database_gate: ProcessDbGate,
):
    class _State(BaseAgentState):
        plugin__progress: str = ""

    marker = tmp_path / "started.marker"
    code = (
        "import meiva\n"
        "meiva.state_update['plugin__progress'] = 'before-cancel'\n"
        f"open({str(marker)!r}, 'w').write('x')\n"
        "import time; time.sleep(30)\n"
    )
    state = _State(messages=[ai_message_with_code(code)], halted=False)
    agent_id = _TID
    stops = ScriptedStops(agent_id)
    runtime, config = make_runtime_and_config(
        AsyncMock(),
        database_gate=database_gate,
        agent_id=agent_id,
        hosted_resources=stops.bind(hosted_resources),
    )

    node_task = asyncio.create_task(
        exec_node_impl(
            cast(BaseAgentState, state),
            runtime,
            config,
            process=SubprocessExecProcess(live_parent_facts(), rng=_rng()),
        )
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and not marker.exists():
        await asyncio.sleep(0.05)
    assert marker.exists(), "exec code never started within 20s — cancel would race boot"
    stops.queue("interrupt")
    cmd = await node_task

    update = cast(dict[str, object], cmd.update)
    assert update.get("plugin__progress") == "before-cancel"
    assert update["halted"] is True
    assert not process_context.in_exec_turn()
