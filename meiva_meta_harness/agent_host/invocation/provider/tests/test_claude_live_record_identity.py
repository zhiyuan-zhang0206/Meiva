import asyncio
import json
from pathlib import Path

import pytest

import base.lm.harness.claude.tests.fake_transport as claude_fakes
from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.values import TimelineItem
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness import TurnCompleted, TurnStarted
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.claude import BridgeConfig
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.delivery import HarnessInput, TextBlock
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    load_claude_context,
    read_claude_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.records.work_steps import ProviderWorkSteps
from meiva_meta_harness.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts

_SESSION = "10000001-0000-4000-8000-100000000001"
_KEY = "streamed-blocks-input"
_STREAMING = Path(claude_fakes.__file__).parent / "fixtures" / "streaming"


async def _live_items(workspace: Path, frames: Path) -> dict[str, TimelineItem]:
    """What the live path publishes for one turn, fed as the host's delivery loop feeds it."""
    emitted = [
        claude_fakes.Emit(frame)
        for line in frames.read_text().splitlines()
        if is_object_dict(frame := object_of(json.loads, line)) and not frame.get("isReplay")
    ]
    session = ClaudeSession(
        BridgeConfig(cwd=workspace),
        environ={"HOME": str(workspace)},
        binding=SessionBinding(),
        transport_factory=claude_fakes.FakeTransportFactory(
            scripts=[[*emitted]], session_id=_SESSION
        ),
        clock=system_clock(),
    )
    items: dict[str, TimelineItem] = {}

    async def publish(item: TimelineItem) -> None:
        items[item.item_id] = item

    steps = ProviderWorkSteps(publish)
    drafts = ProviderReplyDrafts(Harness.CLAUDE_CODE, None)
    await session.start()
    await session.deliver((HarnessInput(_KEY, (TextBlock("do it"),)),))
    origin: tuple[str, int] | None = None
    async with asyncio.timeout(5):
        async for event in session.events():
            if isinstance(event, TurnStarted):
                origin = (event.turn_id, event.generation)
            if origin is None:
                continue
            await drafts.observe(event, origin[0], admitted=True)
            await steps.observe(
                event,
                origin,
                admitted=True,
                input_keys=(_KEY,),
                reply_proven=drafts.proves_reply(event),
            )
            if isinstance(event, TurnCompleted):
                break
    await session.close()
    return items


def _record_items(home: Path, workspace: Path, record: Path) -> dict[str, TimelineItem]:
    path = project_record_path(home, workspace, _SESSION)
    path.parent.mkdir(parents=True)
    _ = path.write_bytes(record.read_bytes())
    context = load_claude_context(home, workspace, _SESSION, (_KEY,))
    assert context is not None
    outcome = read_claude_turn_reply_with_work(
        context, key_uuid(_KEY), _KEY, project_reply="\n".join
    )
    assert outcome is not None
    return {item.item_id: item for item in outcome[1]}


@pytest.mark.parametrize("scenario", ["blank_text_block", "non_streaming_fallback"])
async def test_the_record_replaces_every_live_step_instead_of_adding_a_second_one(
    tmp_path: Path, scenario: str
) -> None:
    home, workspace = tmp_path.resolve() / "provider", tmp_path.resolve() / "workspace"
    workspace.mkdir()
    live = await _live_items(workspace, _STREAMING / scenario / "stream.jsonl")
    recorded = _record_items(home, workspace, _STREAMING / scenario / "record.jsonl")

    # A public reply that never streamed waits for the record, so live may hold fewer items.
    shown = {key: item.payload for key, item in live.items()}
    assert shown.items() <= {key: item.payload for key, item in recorded.items()}.items()
    assert {"MEIVA_HIDE_FROM_USER\nFirst note", "MEIVA_HIDE_FROM_USER\nSecond note"} <= set(
        shown.values()
    )
    merged = [item for item in (live | recorded).values() if item.kind != "tool_call"]
    assert sorted((item.kind, item.payload) for item in merged) == sorted(
        [
            ("reasoning", "plan it"),
            *([("reasoning", "plan more")] if scenario == "blank_text_block" else []),
            ("assistant_message", "MEIVA_HIDE_FROM_USER\nFirst note"),
            ("assistant_message", "MEIVA_HIDE_FROM_USER\nSecond note"),
            ("tool_call_output", "a"),
            ("tool_call_output", "b"),
            ("reasoning", "wrap up"),
            ("assistant_message", "MEIVA_DISPLAY_TO_USER\nAll done"),
        ]
    )
