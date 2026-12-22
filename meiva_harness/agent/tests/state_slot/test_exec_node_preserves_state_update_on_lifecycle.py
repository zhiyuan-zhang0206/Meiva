"""State slot cases: exec node preserves state update on lifecycle."""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

from langchain_core.messages import HumanMessage, RemoveMessage

from base.host.boundary.json_values import is_object_dict
from base.tests.langgraph_views import command_update, update_messages
from meiva.sdk_surface import process_context
from meiva_harness.agent.execution.tests.launch import install_harness_entrypoint
from meiva_harness.agent.graph.exec.node import exec_node_impl
from meiva_harness.agent.graph.exec.process import SubprocessExecProcess
from meiva_harness.agent.graph.exec.tests.process_inputs import live_parent_facts
from meiva_harness.agent.state import AttachEntry, AttachState, BaseAgentState, ContextReset
from meiva_harness.agent.tests.test_state_slot import (
    ai_message_with_code,
    make_runtime_and_config,
    messages_plugin_state_cls,
)
from meiva_harness.agent.tests.test_state_slot import reset_state_slot as reset_state_slot


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


async def test_exec_node_preserves_state_update_on_lifecycle():
    """Merge plugin state updates staged before an exec signals a restart."""

    class _State(BaseAgentState):
        plugin__last_action: str = ""

    code = (
        "import meiva\n"
        "meiva.state_update['plugin__last_action'] = 'about-to-restart'\n"
        "from base.api_contracts.lifecycle_signals import AgentRestart\n"
        "raise AgentRestart\n"
    )
    state = _State(messages=[ai_message_with_code(code)], halted=False)
    runtime, config = make_runtime_and_config(AsyncMock())

    cmd = await exec_node_impl(
        cast(BaseAgentState, state),
        runtime,
        config,
        process=SubprocessExecProcess(live_parent_facts(), rng=_rng()),
    )

    update = command_update(cmd)
    assert update.get("plugin__last_action") == "about-to-restart"
    assert update["halted"] is True
    assert not process_context.in_exec_turn()


async def test_exec_node_keeps_plugin_notes_after_toolmessage():
    state_cls = messages_plugin_state_cls()

    code = (
        "import meiva\n"
        "from langchain_core.messages import HumanMessage\n"
        "meiva.state_update['messages'] = [HumanMessage(content='project note', id='p1')]\n"
    )
    state = state_cls(messages=[ai_message_with_code(code)], halted=False)
    runtime, config = make_runtime_and_config(AsyncMock())

    cmd = await exec_node_impl(
        state, runtime, config, process=SubprocessExecProcess(live_parent_facts(), rng=_rng())
    )

    update = command_update(cmd)
    msgs = update_messages(update)
    assert [m.type for m in msgs] == ["tool", "human"], (
        f"expected [tool, plugin], got {[m.type for m in msgs]}"
    )
    assert msgs[1].id == "p1"
    assert msgs[1].content == "project note"


async def test_exec_node_checkpoints_child_attachment(tmp_path: Path):
    """A normal child registration drains into a media message in the exec update.

    The attach message lands right after the exec
    output in the SAME turn, so the update must contain the packed media
    HumanMessage and a cleared attach channel — not parked pending entries
    for the claim boundary.
    """
    from meiva_harness.messages.kwargs import MeivaMsgType

    # The real exec child rejects attach for a text-only model
    # — boot it with a media-capable model via the per-agent
    # config map the exec path re-emits into the child env (a bare home's
    # env-authority pass drops inherited agent configuration).
    image = tmp_path / "render.png"
    image.write_bytes(b"png")
    code = f"import meiva\nmeiva.self.attach({str(image)!r}, label='render result')"
    state = BaseAgentState(messages=[ai_message_with_code(code)], halted=False)
    runtime, config = make_runtime_and_config(AsyncMock(), {"llm_model": "claude-sonnet-5"})
    home = tmp_path / "home"
    install_harness_entrypoint(home)
    facts = replace(live_parent_facts(), meiva_home=home)

    cmd = await exec_node_impl(
        state, runtime, config, process=SubprocessExecProcess(facts, rng=_rng())
    )

    update = command_update(cmd)
    # Pending is drained (cleared) in the same update — nothing parked.
    assert update["attach"] == AttachState()
    messages = update_messages(update)
    assert len(messages) == 2
    attach_msg = messages[-1]
    assert isinstance(attach_msg, HumanMessage)
    assert attach_msg.additional_kwargs["meiva_msg_type"] == MeivaMsgType.ATTACH.value
    # Interleaved pack: the notice leads, then the file's own caption line.
    # The exec-node context model here is a bare MagicMock (no media
    # capability), so the pack is caption-only — no media block.
    content = attach_msg.content
    assert isinstance(content, list)
    blocks = [block for block in content if is_object_dict(block)]
    assert len(blocks) == len(content)
    assert [block["type"] for block in blocks] == ["text", "text"]
    assert "Files attached during this turn" in str(blocks[0]["text"])
    assert "render.png" in str(blocks[1]["text"])


# meiva:note
# A compaction (SystemHalt) replaces the whole history, so plugin notes and attachments from the
# same call must not leak into the update.
async def test_exec_node_compact_path_drops_notes_and_findings(tmp_path: Path):

    state_cls = messages_plugin_state_cls()
    # The real exec child rejects attach for a text-only model
    # — boot it with a media-capable model via the per-agent
    # config map the exec path re-emits into the child env (a bare home's
    # env-authority pass drops inherited agent configuration).
    image = tmp_path / "render.png"
    image.write_bytes(b"png")
    code = (
        "import meiva\n"
        "from langchain_core.messages import HumanMessage\n"
        "meiva.state_update['messages'] = [HumanMessage(content='x')]\n"
        f"meiva.self.attach({str(image)!r})\n"
        "from meiva.support.lifecycle import SystemHalt\n"
        "raise SystemHalt('what matters')\n"
    )
    state = state_cls(
        messages=[ai_message_with_code(code)],
        halted=False,
        attach=AttachState(pending=[AttachEntry(path="/previous.png", label=None)]),
    )
    runtime, config = make_runtime_and_config(AsyncMock(), {"llm_model": "claude-sonnet-5"})
    home = tmp_path / "home"
    install_harness_entrypoint(home)
    facts = replace(live_parent_facts(), meiva_home=home)

    cmd = await exec_node_impl(
        state, runtime, config, process=SubprocessExecProcess(facts, rng=_rng())
    )

    update = command_update(cmd)
    [removal] = update_messages(update)
    assert isinstance(removal, RemoveMessage)
    reset = update["context_reset"]
    assert isinstance(reset, ContextReset)
    [summary] = reset.tail
    assert "what matters" in summary.text
    assert update.get("halted") is False
    assert "attach" not in update
