"""Timeline v4 single-table page, quote admission, and SSE replay validation tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.inbox.quote import HostFileQuote, HostMessageQuote
from base.api_contracts.conversation.timeline.timeline_v4 import (
    RunStateFrame,
    TimelineItemKind,
    TimelineItemStatus,
    TimelinePageV4,
)
from mmhr.agent_host.invocation.host_runtime.interactions.quote_admission import (
    valid_host_quote,
)
from mmhr.browser_http.live_chat import parse_after_rev
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.mapping import publication_item_write
from mmhr.domain.timeline.v4_store import TimelineStoreV4

from ..host_fixture import fixture_host


def _request(*, query: bytes = b"", headers: tuple[tuple[bytes, bytes], ...] = ()) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/agents/1/stream",
            "query_string": query,
            "headers": list(headers),
        }
    )


def test_parse_after_rev_prefers_last_event_id_and_fails_closed() -> None:
    assert parse_after_rev(_request()) is None
    assert parse_after_rev(_request(query=b"after_rev=0")) == 0
    assert parse_after_rev(_request(query=b"after_rev=42")) == 42
    assert (
        parse_after_rev(_request(query=b"after_rev=10", headers=((b"last-event-id", b"25"),))) == 25
    )
    for bad_query in (
        b"after_rev=abc",
        b"after_rev=-1",
        b"after_rev=01",
        b"foo=1",
        b"after_rev=1&after_rev=2",
    ):
        with pytest.raises(HTTPException) as exc:
            _ = parse_after_rev(_request(query=bad_query))
        assert exc.value.status_code == 400


async def test_an_answer_is_quoted_as_the_users_words(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path.resolve())
    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user"),
            OperationKey("op-1"),
            InboxKind.QUESTION_ANSWER,
            'Re: question #1 "Ship it?"\n\nAnswer: yes',
        )
    )
    assert await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostMessageQuote(source_item_id="inbox:1", text="yes", role="user"),
    )
    assert not await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostMessageQuote(source_item_id="inbox:1", text="yes", role="assistant"),
    )


async def test_single_table_page_and_quote_admission(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path.resolve())
    _ = writes.accept(
        InboundRequest(
            AGENT, OriginPrincipal("user"), OperationKey("op-1"), InboxKind.USER, "hello"
        )
    )
    now = datetime(2026, 12, 21, tzinfo=UTC)
    store = TimelineStoreV4()
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = store.append_item(
            conn,
            publication_item_write(
                item_id="pub:r1",
                source_key="r1",
                content="world",
                created_at=now,
                status=TimelineItemStatus.COMPLETED,
            ),
        )
        page = store.read_page(conn, limit=10).to_wire(
            run=RunStateFrame(run_status="idle"), server_now=now.isoformat()
        )
    assert isinstance(page, TimelinePageV4)
    assert [it.kind for it in page.items] == [
        TimelineItemKind.USER_MESSAGE,
        TimelineItemKind.ASSISTANT_MESSAGE,
    ]
    assert await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostMessageQuote(source_item_id="inbox:1", text="hello", role="user"),
    )
    assert await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostMessageQuote(source_item_id="pub:r1", text="world", role="assistant"),
    )
    assert not await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostMessageQuote(source_item_id="inbox:1", text="hello", role="assistant"),
    )
    assert not await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostMessageQuote(source_item_id="missing:1", text="x", role="user"),
    )
    # File quotes: workspace-relative paths without source_item_id pass boundary checks;
    # traversals, absolute paths, home paths, URLs, and orphan `via` fail closed.
    assert await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostFileQuote(kind="file", path="to_user.md", text="status"),
    )
    assert await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostFileQuote(kind="file", path="src/app.py", text="x = 1", line_range="L10-L12"),
    )
    for bad_path in ("../secret", "a/../../etc/passwd", "/etc/passwd", "~/secret", "file:///a"):
        assert not await valid_host_quote(
            writes,
            OriginPrincipal("user"),
            AGENT,
            HostFileQuote(kind="file", path=bad_path, text="x"),
        )
    assert not await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostFileQuote(kind="file", path="docs/a.md", text="x", via=("index.md",)),
    )
    assert await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostFileQuote(
            kind="file",
            path="/opt/shared name.md",
            text="linked",
            source_item_id="pub:r1",
            via=("index.md",),
        ),
    )
    assert not await valid_host_quote(
        writes,
        OriginPrincipal("user"),
        AGENT,
        HostFileQuote(
            kind="file", path="/opt/shared.md", text="linked", source_item_id="missing:1"
        ),
    )
