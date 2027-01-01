"""A turn that the user started ends with something the user can see, or the Agent is asked once."""

from __future__ import annotations

import asyncio
import json
from base64 import b64encode
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import pytest

from base.agents.messages.reply_intent import (
    DISPLAY_TO_USER,
    HIDE_FROM_USER,
    REPLY_INVISIBLE_RESEND,
    REPLY_VISIBILITY_RESEND,
)
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.questions.ask import AnswerQuestions, parse_ask_items
from base.api_contracts.harness.arp.jsonl import CommittedInput, CommittedTurn, TurnRef, input_uuid
from base.api_contracts.harness.values import TimelineItem
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_sequence
from base.lm.harness.claude.delivery import key_uuid
from base.log import logger
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
    ResolvedQuestions,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.startup import (
    catch_up_timeline,
    record_observations,
)
from mmhr.agent_host.invocation.projected_turn import observe_meiva_turn
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    meiva_evidence,
    write_projection,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from mmhr.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from mmhr.domain.timeline.v4_store import TimelineStoreV4

from .claude_record_fixture import (
    AGENT,
    QueuedLane,
    accept_batch,
    from_peer,
    from_user,
    project_own,
    record_config,
    record_host,
    record_path,
    record_row,
    record_time,
    recover,
    running_driver,
    said,
    take_batch,
    write_turn,
)

_SUMMARY = "Told the user that the export works."
_SIGNATURE = b64encode(b"\x12\x09narration\x18\x01").decode()


def _write_narrated_turn(
    path: Path,
    key: str,
    closing: str,
    *,
    note: str | None = None,
    signature: str = _SIGNATURE,
    at: datetime | None = None,
) -> None:
    """A turn as Claude 5.6 records it: what it wrote before a tool call is a summary in a
    `thinking` block. A short `note` stays text."""
    first = key_uuid(key)
    said_block: dict[str, object] = (
        {"type": "thinking", "thinking": _SUMMARY, "signature": signature}
        if note is None
        else {"type": "text", "text": note}
    )
    call = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "true"}}
    result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}
    ids = [key_uuid(f"{key}:{step}") for step in ("said", "call", "result", "closing")]
    rows = [
        record_row("user", first, None, [{"type": "text", "text": "Q"}], message_id="", at=at),
        record_row("assistant", ids[0], first, [said_block], message_id="m1", at=at),
        record_row(
            "assistant",
            ids[1],
            ids[0],
            [call],
            message_id="m1",
            stop_reason="tool_use",
            block=1,
            at=at,
        ),
        record_row("user", ids[2], ids[1], [result], message_id="", at=at),
        record_row(
            "assistant",
            ids[3],
            ids[2],
            [{"type": "text", "text": closing}],
            message_id="m2",
            stop_reason="end_turn",
            at=at,
        ),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.writelines(json.dumps(row) + "\n" for row in rows)


def _requests(writes: HostLocalWrites) -> list[str]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_sequence(
            conn.execute(
                "SELECT content FROM host_inbox WHERE kind = ? ORDER BY id",
                (InboxKind.REPLY_VISIBILITY.value,),
            ).fetchall()
        )
    result: list[str] = []
    for row in rows:
        match row:
            case (object() as content,):
                result.append(str(content))
            case other:
                raise AssertionError(f"Expected 1-column content row, got {other!r}")
    return result


async def test_an_answer_given_only_between_tool_calls_is_asked_for_once(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    lane = QueuedLane()
    writes, config = record_host(home, lane), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    _write_narrated_turn(record_path(config), key, f"{HIDE_FROM_USER}\nDone, see above.")
    await asyncio.sleep(0)
    lane.event.clear()
    messages: list[str] = []
    sink = logger.add(
        lambda message: messages.append(message.record["message"]),
        filter=lambda record: "without a reply" in record["message"],
    )
    try:
        for _time in range(2):
            await project_own(writes, config)
            assert _requests(writes) == [REPLY_INVISIBLE_RESEND]
    finally:
        logger.remove(sink)
    # Written, the request wakes the lane.
    assert lane.event.is_set()
    (message,) = messages
    assert message.startswith("claude_code turn ") and message.endswith(
        "(invisible, 1 rewritten notes)"
    )
    # The rewritten summary is no reply.
    assert not any(_SUMMARY in text for text in said(writes))


@pytest.mark.parametrize("signature", ["A", "\u00e9", ""])
async def test_a_signature_of_another_format_only_counts_nothing(
    tmp_path: Path, signature: str
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("Q"))
    _write_narrated_turn(record_path(config), key, f"{HIDE_FROM_USER}\nDone.", signature=signature)
    await project_own(writes, config)
    assert _requests(writes) == [REPLY_INVISIBLE_RESEND]
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.published


@pytest.mark.parametrize("closing", [f"{HIDE_FROM_USER}\nDone.", "Done."])
@pytest.mark.parametrize("projected", [True, False])
async def test_a_turn_of_an_earlier_host_process_is_never_asked(
    tmp_path: Path, closing: str, projected: bool
) -> None:
    """The first start after an update, or on another machine: the turn is in the record, and the
    earlier Host may have left it recorded but not published."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("Q"))
    long_ago = system_clock().now() - timedelta(days=90)
    _write_narrated_turn(record_path(config), key, closing, at=long_ago)
    if projected:
        _ = await running_driver(writes, config).startup(AGENT)
    for _time in range(2):
        _ = await recover(writes, config)
        assert _requests(writes) == []
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.published


@pytest.mark.parametrize("user_first", [True, False])
async def test_a_user_who_writes_into_the_turn_of_a_peer_awaits_a_reply(
    tmp_path: Path, user_first: bool
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    requests = [from_user("Q"), from_peer("P")]
    ids = [
        writes.accept(request).receipt.inbox_id
        for request in (requests if user_first else reversed(requests))
    ]
    key = take_batch(writes, *ids)
    _write_narrated_turn(record_path(config), key, f"{HIDE_FROM_USER}\nDone.")
    await project_own(writes, config)
    assert _requests(writes) == [REPLY_INVISIBLE_RESEND]


async def test_the_turn_that_answers_the_request_is_not_asked_again(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    hidden = f"{HIDE_FROM_USER}\nNothing to add."
    _write_narrated_turn(record_path(config), key, hidden)
    await project_own(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_sequence(
            conn.execute(
                "SELECT id FROM host_inbox WHERE kind = ?", (InboxKind.REPLY_VISIBILITY.value,)
            ).fetchall()
        )
    match rows:
        case [(int() as request_id,)]:
            pass
        case other:
            raise AssertionError(f"Expected one reply visibility request id, got {other!r}")
    again = combined_input_key(AGENT, [request_id])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        at = record_time().isoformat()
        record_delivery_batch(conn, again, [request_id], agent=AGENT, created_at=at)
    _write_narrated_turn(
        record_path(config), again, hidden, at=record_time() + timedelta(minutes=5)
    )
    await project_own(writes, config)
    assert _requests(writes) == [REPLY_INVISIBLE_RESEND]


def _ask(writes: HostLocalWrites) -> None:
    def authorize(_conn: Connection) -> None: ...

    _ = HostQuestions(writes, system_clock().now).ask(
        AGENT, parse_ask_items([{"title": "Which?"}]), OperationKey("ask"), authorize
    )


async def test_a_question_asked_during_the_turn_is_an_answer(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    _ask(writes)
    _write_narrated_turn(record_path(config), key, f"{HIDE_FROM_USER}\nDone.")
    await project_own(writes, config)
    assert _requests(writes) == []


async def test_a_question_of_an_earlier_turn_answers_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _ask(writes)
    _, key = accept_batch(writes, from_user("Q"))
    later = system_clock().now() + timedelta(minutes=1)
    _write_narrated_turn(record_path(config), key, f"{HIDE_FROM_USER}\nDone.", at=later)
    await project_own(writes, config)
    assert _requests(writes) == [REPLY_INVISIBLE_RESEND]


_CHOICE: dict[str, object] = {
    "title": "Which?",
    "type": "single_select",
    "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
}
_TEXT: dict[str, object] = {"title": "Why?"}


@pytest.mark.parametrize("closing", [f"{HIDE_FROM_USER}\nDone.", "Done."])
@pytest.mark.parametrize(
    ("questions", "replies", "waits"),
    [
        ([_CHOICE], ["1"], False),
        ([_CHOICE], [None], False),
        ([_TEXT], [None], False),
        ([_CHOICE, _CHOICE], ["1", None], False),
        ([_CHOICE], ["1\nComment: why not B?"], True),
        ([_TEXT], ["What does it cost?"], True),
        ([_CHOICE, _TEXT], ["1", "What does it cost?"], True),
        ([_TEXT, _CHOICE], ["What does it cost?", None], True),
    ],
)
async def test_an_answered_question_awaits_a_reply_only_when_the_user_wrote_something(
    tmp_path: Path,
    questions: list[dict[str, object]],
    replies: list[str | None],
    waits: bool,
    closing: str,
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    asked = HostQuestions(writes, system_clock().now)
    ids = asked.ask(AGENT, parse_ask_items(questions), OperationKey("ask"), lambda _conn: None).ids
    results = [
        {"id": identifier} if reply is None else {"id": identifier, "reply": reply}
        for identifier, reply in zip(ids, replies, strict=True)
    ]
    answered = asked.answer(
        AGENT,
        AnswerQuestions.model_validate({"expected_ids": ids, "results": results}),
        OperationKey("answer"),
        OriginPrincipal("user:fixture"),
    )
    assert isinstance(answered, ResolvedQuestions)
    key = take_batch(writes, answered.inbox_id)
    later = system_clock().now() + timedelta(minutes=1)
    _write_narrated_turn(record_path(config), key, closing, at=later)
    await project_own(writes, config)
    assert len(_requests(writes)) == int(waits)


@pytest.mark.parametrize("minutes", [5, 0])
async def test_a_turn_that_another_one_follows_in_the_record_is_not_asked(
    tmp_path: Path, minutes: int
) -> None:
    """Both are read at once, and the user's second message was answered."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, first = accept_batch(writes, from_user("Q"))
    _, second = accept_batch(writes, from_user("Second"))
    _write_narrated_turn(record_path(config), first, f"{HIDE_FROM_USER}\nDone.")
    later = record_time() + timedelta(minutes=minutes)
    write_turn(record_path(config), second, "Second", at=later)
    await project_own(writes, config)
    assert _requests(writes) == []


async def test_a_short_visible_note_between_tool_calls_is_an_answer(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    _write_narrated_turn(
        record_path(config), key, f"{HIDE_FROM_USER}\nDone.", note=f"{DISPLAY_TO_USER}\nYes."
    )
    await project_own(writes, config)
    assert _requests(writes) == []


@pytest.mark.parametrize(
    ("request_from", "marker", "asked"),
    [
        (from_peer, f"{HIDE_FROM_USER}\n", []),
        (from_peer, "", []),
        (from_user, "", [REPLY_VISIBILITY_RESEND]),
        (from_user, f"{DISPLAY_TO_USER}\n", []),
    ],
)
async def test_only_a_user_is_owed_a_reply(
    tmp_path: Path,
    request_from: Callable[[str], InboundRequest],
    marker: str,
    asked: list[str],
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, request_from("Q"))
    write_turn(record_path(config), key, "Q", marker=marker)
    await project_own(writes, config)
    assert _requests(writes) == asked


@pytest.mark.parametrize(
    ("payload", "before", "asked"),
    [
        ("No marker", None, [REPLY_VISIBILITY_RESEND]),
        # The closing text has the wrong form, whatever the user saw before it.
        ("No marker", f"{DISPLAY_TO_USER}\nOne moment.", [REPLY_VISIBILITY_RESEND]),
        (f"{HIDE_FROM_USER}\nDone.", None, [REPLY_INVISIBLE_RESEND]),
        (f"{HIDE_FROM_USER}\nDone.", f"{DISPLAY_TO_USER}\nYes.", []),
        (f"{DISPLAY_TO_USER}\nDone.", None, []),
    ],
)
@pytest.mark.parametrize("dropped", [False, True])
async def test_the_meiva_harness_is_asked_by_the_same_rule(
    tmp_path: Path, payload: str, before: str | None, asked: list[str], dropped: bool
) -> None:
    """With `dropped`, the harness notes behind the closing text that it recovered its thinking."""
    said_items = [
        TimelineItem(kind="assistant_message", item_id=name, payload=text, explicit_visibility=True)
        for name, text in (("before", before), ("final", payload))
        if text is not None
    ]
    note = TimelineItem(
        kind="system_note",
        item_id="note",
        source="thinking_dropped",
        payload="Answered without that thinking.",
    )
    writes = record_host(tmp_path.resolve(), QueuedLane())
    inbox_id, key = accept_batch(writes, from_user("Q"))
    turn = CommittedTurn(
        ref=TurnRef(session_id=str(AGENT), turn_id="2", checkpoint_id="checkpoint"),
        status="completed",
        started_at=record_time(),
        ended_at=record_time(),
        inputs=(
            CommittedInput(input_key=key, input_uuid=UUID(input_uuid(key)), inbox_id=inbox_id),
        ),
        reply=next(
            (
                item.payload.removeprefix(f"{DISPLAY_TO_USER}\n")
                for item in reversed(said_items)
                if item.payload.startswith(DISPLAY_TO_USER)
            ),
            None,
        ),
        items=(*said_items, *([note] if dropped else [])),
        context=None,
    )
    for _time in range(2):
        _ = await record_observations(
            writes,
            system_clock(),
            lambda _agent, _harness: RecordProfile("meiva"),
            AGENT,
            (observe_meiva_turn(turn),),
            (),
        )
        _ = await catch_up_timeline(
            writes,
            system_clock(),
            AGENT,
            lambda _turn, _keys: meiva_evidence(turn),
            lambda: False,
            record_time(),
        )
    assert _requests(writes) == asked


async def test_checkpoint_places_peer_and_user_inputs_between_work(tmp_path: Path) -> None:
    writes = record_host(tmp_path.resolve(), QueuedLane())
    receipts = tuple(
        writes.accept(request).receipt
        for request in (from_user("Start"), from_peer("Peer note"), from_user("Steer"))
    )
    first, peer, user = (receipt.inbox_id for receipt in receipts)
    turn = CommittedTurn(
        ref=TurnRef(session_id=str(AGENT), turn_id="2", checkpoint_id="checkpoint"),
        status="completed",
        started_at=record_time(),
        ended_at=record_time(),
        inputs=tuple(
            CommittedInput(
                input_key=receipt.inbox_operation_id,
                input_uuid=UUID(input_uuid(receipt.inbox_operation_id)),
                inbox_id=receipt.inbox_id,
            )
            for receipt in receipts
        ),
        reply="Done",
        items=(
            TimelineItem(item_id="first", kind="user_message", inbound_id=first, payload="Start"),
            TimelineItem(item_id="a", kind="reasoning", payload="First step"),
            TimelineItem(item_id="peer", kind="user_message", inbound_id=peer, payload="Peer note"),
            TimelineItem(item_id="b", kind="reasoning", payload="Second step"),
            TimelineItem(item_id="user", kind="user_message", inbound_id=user, payload="Steer"),
            TimelineItem(item_id="reply", kind="assistant_message", payload="Done"),
        ),
        context=None,
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        store = TimelineStoreV4()
        _, before = store.head_cursor(conn)
        _ = write_projection(
            conn, observe_meiva_turn(turn), meiva_evidence(turn), now=record_time()
        )
        settled = store.read_page(conn).items
        assert [(row.kind.value, row.inbox_id) for row in settled] == [
            ("user_message", first),
            ("reasoning", None),
            ("system_note", peer),
            ("reasoning", None),
            ("user_message", user),
            ("assistant_message", None),
        ]
        assert store.read_page(conn, before_seq=int(settled[3].seq)).items == settled[:3]
        assert store.read_page(conn, after_seq=int(settled[2].seq)).items == settled[3:]
        revisions = store.read_changes_since(conn, before).items
        assert {row.item_id: row.seq for row in revisions} == {
            row.item_id: row.seq for row in settled
        }
