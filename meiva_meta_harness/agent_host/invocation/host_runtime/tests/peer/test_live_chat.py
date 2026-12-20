import asyncio
from uuid import UUID

import pytest

from base.api_contracts.conversation.live_chat import ConversationDraft, DraftBlock
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)

_AGENT = UUID("0190a000-0000-7000-8000-00000000f006")


async def test_subscription_attaches_and_coalesces_to_current_state() -> None:
    streams = ConversationStreams()
    draft: ConversationDraft | None = None

    async def authorize() -> None:
        return

    async with streams.subscribe(_AGENT, authorize, lambda: draft) as frames:
        assert b'"version":0' in await anext(frames)
        assert b'"draft":null' in await anext(frames)
        for value in ("first", "last"):
            draft = ConversationDraft(
                turn="turn", blocks=(DraftBlock(id="0", text=value),), work=()
            )
            streams.draft_changed(_AGENT)
            streams.invalidate(_AGENT)
        async with asyncio.timeout(1):
            assert b'"version":2' in await anext(frames)
            assert b'"text":"last"' in await anext(frames)
    async with streams.subscribe(_AGENT, authorize, lambda: draft) as reopened:
        assert b'"version":0' in await anext(reopened)
        assert b'"text":"last"' in await anext(reopened)


async def test_subscription_rechecks_authority_before_emitting() -> None:
    streams = ConversationStreams()
    granted = True

    async def authorize() -> None:
        if not granted:
            raise PermissionError

    async with streams.subscribe(_AGENT, authorize, lambda: None) as frames:
        assert b'"version":0' in await anext(frames)
        granted = False
        with pytest.raises(PermissionError):
            _ = await anext(frames)
