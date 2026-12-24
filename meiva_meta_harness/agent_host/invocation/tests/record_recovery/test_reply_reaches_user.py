"""A turn that the user started ends with something the user can see, or the Agent is asked once."""

from __future__ import annotations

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
from base.api_contracts.conversation.ask import AnswerQuestions, parse_ask_items
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.arp.jsonl import CommittedInput, CommittedTurn, TurnRef, input_uuid
from base.api_contracts.harness.values import TimelineItem
from base.clock.tests.fakes import system_clock
from base.lm.harness.claude.delivery import key_uuid
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
    ResolvedQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.startup import (
    catch_up_timeline,
    record_observations,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import observe_meiva_turn
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    meiva_evidence,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal

from .claude_record_fixture import (
    AGENT,
    QueuedLane,
    accept_batch,
    from_peer,
    from_user,
    record_config,
    record_host,
    record_path,
    record_row,
    record_time,
    recover,
    said,
    take_batch,
    write_turn,
)

_SUMMARY = "Told the user that the export works."
_SIGNATURE = b64encode(b"\x12\x09narration\x18\x01").decode()


def _write_narrated_turn(
    path: Path, key: str, closing: str, *, note: str | None = None, at: datetime | None = None
) -> None:
    """A turn as Claude 5.6 records it: what it wrote before a tool call is a summary in a
    `thinking` block. A short `note` stays text."""
    first = key_uuid(key)
    said_block: dict[str, object] = (
        {"type": "thinking", "thinking": _SUMMARY, "signature": _SIGNATURE}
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
        return [
            str(content)
            for (content,) in conn.execute(
                "SELECT content FROM host_inbox WHERE kind = ? ORDER BY id",
                (InboxKind.REPLY_VISIBILITY.value,),
            )
        ]


async def test_an_answer_given_only_between_tool_calls_is_asked_for_once(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    _write_narrated_turn(record_path(config), key, f"{HIDE_FROM_USER}\nDone, see above.")
    events: list[object] = []
    sink = logger.add(
        lambda message: events.append(
            (message.record["extra"].get("fault"), message.record["extra"].get("rewritten_notes"))
        ),
        filter=lambda record: record["extra"].get("event") == "reply_not_shown",
    )
    try:
        for _time in range(2):
            _ = await recover(writes, config)
            assert _requests(writes) == [REPLY_INVISIBLE_RESEND]
    finally:
        logger.remove(sink)
    assert events == [("invisible", 1)]
    # The rewritten summary is no reply.
    assert not any(_SUMMARY in text for text in said(writes))


async def test_the_turn_that_answers_the_request_is_not_asked_again(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    hidden = f"{HIDE_FROM_USER}\nNothing to add."
    _write_narrated_turn(record_path(config), key, hidden)
    _ = await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        ((request_id,),) = conn.execute(
            "SELECT id FROM host_inbox WHERE kind = ?", (InboxKind.REPLY_VISIBILITY.value,)
        ).fetchall()
    again = combined_input_key(AGENT, [request_id])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        at = record_time().isoformat()
        record_delivery_batch(conn, again, [request_id], agent=AGENT, created_at=at)
    _write_narrated_turn(
        record_path(config), again, hidden, at=record_time() + timedelta(minutes=5)
    )
    _ = await recover(writes, config)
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
    _ = await recover(writes, config)
    assert _requests(writes) == []


async def test_a_question_of_an_earlier_turn_answers_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _ask(writes)
    _, key = accept_batch(writes, from_user("Q"))
    later = system_clock().now() + timedelta(minutes=1)
    _write_narrated_turn(record_path(config), key, f"{HIDE_FROM_USER}\nDone.", at=later)
    _ = await recover(writes, config)
    assert _requests(writes) == [REPLY_INVISIBLE_RESEND]


_CHOICE: dict[str, object] = {"title": "Which?", "type": "single_select", "options": ["A", "B"]}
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
    _ = await recover(writes, config)
    assert len(_requests(writes)) == int(waits)


async def test_a_turn_that_took_no_message_is_not_asked(tmp_path: Path) -> None:
    """A command such as `/compact` runs in the session and is no message in the inbox."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    write_turn(record_path(config), key, "Q")
    write_turn(
        record_path(config),
        "a command",
        "/compact",
        marker=f"{HIDE_FROM_USER}\n",
        at=record_time() + timedelta(minutes=5),
    )
    _ = await recover(writes, config)
    assert _requests(writes) == []


async def test_a_turn_that_another_one_follows_in_the_record_is_not_asked(tmp_path: Path) -> None:
    """Both are read at once, and the user's second message was answered."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, first = accept_batch(writes, from_user("Q"))
    _, second = accept_batch(writes, from_user("Second"))
    _write_narrated_turn(record_path(config), first, f"{HIDE_FROM_USER}\nDone.")
    write_turn(record_path(config), second, "Second", at=record_time() + timedelta(minutes=5))
    _ = await recover(writes, config)
    assert _requests(writes) == []


async def test_a_short_visible_note_between_tool_calls_is_an_answer(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Q"))
    _write_narrated_turn(
        record_path(config), key, f"{HIDE_FROM_USER}\nDone.", note=f"{DISPLAY_TO_USER}\nYes."
    )
    _ = await recover(writes, config)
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
    _ = await recover(writes, config)
    assert _requests(writes) == asked


@pytest.mark.parametrize(
    ("payload", "asked"),
    [
        ("No marker", [REPLY_VISIBILITY_RESEND]),
        (f"{HIDE_FROM_USER}\nDone.", [REPLY_INVISIBLE_RESEND]),
        (f"{DISPLAY_TO_USER}\nDone.", []),
    ],
)
async def test_the_meiva_harness_is_asked_by_the_same_rule(
    tmp_path: Path, payload: str, asked: list[str]
) -> None:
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
        reply="Done." if not asked else None,
        items=(
            TimelineItem(
                kind="assistant_message",
                item_id="final",
                payload=payload,
                explicit_visibility=True,
            ),
        ),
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
            writes, system_clock(), AGENT, lambda _turn, _keys: meiva_evidence(turn), lambda: False
        )
    assert _requests(writes) == asked
