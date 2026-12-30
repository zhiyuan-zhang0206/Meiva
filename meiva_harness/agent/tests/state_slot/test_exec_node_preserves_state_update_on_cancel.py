# meiva:note
# State slot case: a cancel still merges the plugin's state update into the exec command.

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Coroutine
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

from langgraph.runtime import Runtime

from base.clock import Clock, ClockConfig
from base.cluster.tests.machine_identity import machine_identity as machine_identity
from meiva.sdk_surface.context.process import process_context
from meiva_harness.agent.graph.exec.node import exec_node_impl
from meiva_harness.agent.graph.exec.process import SubprocessExecProcess
from meiva_harness.agent.graph.exec.tests.process_inputs import live_parent_facts
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_stops import ScriptedStops
from meiva_harness.agent.state import BaseAgentState
from meiva_harness.agent.tests.test_state_slot import ai_message_with_code, make_runtime_and_config
from meiva_harness.agent.tests.test_state_slot import reset_state_slot as reset_state_slot
from meiva_harness.context.turn.resources import HostedTurnResources
from meiva_harness.context.turn.tests.fixtures import hosted_resources as hosted_resources

_TID = 7


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


# meiva:note
# Deadline time stands still while every sleep is real, so the grace the node gives a cancelled
# child never runs out and the node waits for the child to exit on its own. On a loaded CI runner
# the child's cleanup after the interrupt (traceback, result envelope write) outlasted the 2.0s
# wall-clock grace; the node then hard-stopped it before it published its state update, which is
# the grace working as designed and not what this test is about.
class _StillDeadlineTimers:
    def __init__(self) -> None:
        self._now = time.monotonic()

    def monotonic(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def asleep(self, seconds: float) -> Coroutine[object, object, None]:
        return asyncio.sleep(seconds)


# meiva:note
# In the cancel path, the state_update written by the plugin before the cancel still merges into
# Command. The cancel is a stop the host's stop authority hands the watcher, queued only after the exec code has
# provably started: a marker file the code writes after its state_update (subprocess boot,
# `import meiva` plus plugins, takes about 1-2s, so a fixed short delay would race it on CI).
# The plugin first writes its state update, proves it ran, then sleeps long enough to be cancelled.
async def test_exec_node_preserves_state_update_on_cancel(
    tmp_path: Path,
    hosted_resources: HostedTurnResources,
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
        agent_id=agent_id,
        hosted_resources=stops.bind(hosted_resources),
    )
    timers = _StillDeadlineTimers()
    runtime = Runtime(
        context=replace(
            runtime.context,
            clock_factory=lambda: Clock(ClockConfig("UTC", "UTC"), timers=timers),
        )
    )

    node_task = asyncio.create_task(
        exec_node_impl(
            cast(BaseAgentState, state),
            runtime,
            config,
            process=SubprocessExecProcess(live_parent_facts(tmp_path), rng=_rng()),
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
