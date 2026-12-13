from __future__ import annotations

from asyncio import create_task, sleep
from uuid import UUID

from base.api_contracts.live_chat import RuntimeDraft, TimelineHead
from services.agent_runner.agent_host.invocation.owner_runtime.peer.live_chat import LiveChatWatch

_AGENT = UUID("01900000-0000-7000-8000-000000000001")


async def test_watch_delivers_new_events_immediately_and_fences_restarts_and_gaps() -> None:
    watch = LiveChatWatch((_AGENT,), "a" * 32)
    start = await watch.wait(_AGENT, 9, None)
    waiting = create_task(watch.wait(_AGENT, 9, start.cursor))
    await sleep(0)
    assert not waiting.done()
    draft = RuntimeDraft(inbox_id="9", block=0, index=0, text="visible")
    watch.publish(_AGENT, 9, draft)
    batch = await waiting
    assert batch.events == (draft,)
    assert not batch.reset

    for _ in range(34):
        watch.publish(_AGENT, 9, TimelineHead())
    gap = await watch.wait(_AGENT, 9, batch.cursor)
    assert gap.reset and not gap.events

    watch.publish(_AGENT, 10, TimelineHead())
    watch.publish(_AGENT, 9, draft)
    generation = await watch.wait(_AGENT, 10, gap.cursor)
    assert generation.reset and not generation.events
    cold = await LiveChatWatch((_AGENT,), "b" * 32).wait(_AGENT, 10, generation.cursor)
    assert cold.reset and not cold.events
