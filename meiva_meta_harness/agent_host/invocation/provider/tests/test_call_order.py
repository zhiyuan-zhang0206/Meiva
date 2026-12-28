"""The steps of a record stand as in the context of the model: calls, then their outputs."""

import json
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.clock import utc_now
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.provider.records.call_order import in_context_order
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    load_claude_context,
    read_claude_turn_reply_with_work,
)
from meiva_meta_harness.agent_host.invocation.provider.records.codex_record import (
    read_codex_turn_reply_with_work,
    scan_codex_record,
)

_SESSION, _TURN = str(UUID(int=1)), str(UUID(int=2))
_KEY = "call-order-input"


type _Kind = Literal["tool_call", "tool_call_output", "reasoning"]


def _step(kind: _Kind, key: str) -> TimelineItem:
    return TimelineItem(item_id=work_item_id(kind, key), kind=kind, payload=f"{kind} {key}")


def _steps(script: str) -> list[TimelineItem]:
    """`c1` is a call, `o1` its output and `t1` a thought."""
    kinds: dict[str, _Kind] = {"c": "tool_call", "o": "tool_call_output", "t": "reasoning"}
    return [_step(kinds[word[0]], word[1:]) for word in script.split()]


def _script(steps: tuple[TimelineItem, ...]) -> str:
    letters = {"tool_call": "c", "tool_call_output": "o", "reasoning": "t"}
    return " ".join(letters[step.kind] + step.payload.rsplit(" ", 1)[-1] for step in steps)


def _ordered(script: str, *messages: str) -> str:
    """`messages` names the calls of each model message, such as `123`."""
    named = {work_item_id("tool_call", call): message for message in messages for call in message}
    return _script(in_context_order(_steps(script), named))


def test_outputs_follow_all_calls_of_their_message() -> None:
    assert _ordered("c1 c2 c3 o1 o2 o3") == "c1 c2 c3 o1 o2 o3"
    assert _ordered("c1 o1 c2 o2 c3 o3", "123") == "c1 c2 c3 o1 o2 o3"
    assert _ordered("c1 c2 o1 c3 o3 o2 c4 o4 c5 o5", "123", "45") == "c1 c2 c3 o1 o2 o3 c4 c5 o4 o5"


def test_only_a_message_or_a_run_in_parallel_joins_calls() -> None:
    assert _ordered("c1 o1 c2 o2") == "c1 o1 c2 o2"
    assert _ordered("c1 o1 c2 o2", "1", "2") == "c1 o1 c2 o2"
    # What stands between two calls keeps its place, also when an output comes late.
    assert _ordered("c1 t1 c2 o2 o1", "1", "2") == "c1 o1 t1 c2 o2"


def test_a_step_without_its_other_half_keeps_its_place() -> None:
    assert _ordered("o0 c1 c2 o2", "12") == "o0 c1 c2 o2"


def test_a_claude_record_that_holds_outputs_between_calls_of_a_message(tmp_path: Path) -> None:
    home, workspace = tmp_path / "provider", tmp_path / "workspace"
    workspace.mkdir()
    path = project_record_path(home, workspace, _SESSION)
    path.parent.mkdir(parents=True)
    input_id = key_uuid(_KEY)
    rows: list[dict[str, object]] = []

    def add(
        role: str, content: object, message: str | None = None, stop: str | None = None
    ) -> None:
        body: dict[str, object] = {"role": role, "content": content}
        if message is not None:
            body.update(id=message, stop_reason=stop)
        rows.append(
            {
                "uuid": f"row-{len(rows)}" if rows else input_id,
                "parentUuid": rows[-1]["uuid"] if rows else None,
                "sessionId": _SESSION,
                "type": role,
                "isSidechain": False,
                "timestamp": f"2026-12-14T03:00:{len(rows):02}.000Z",
                "message": body,
            }
        )

    add("user", "go")
    for word, message in zip(
        ["c1", "o1", "c2", "c3", "o3", "o2", "c4", "o4", "c5", "o5"],
        ["first"] * 6 + ["second"] * 4,
        strict=True,
    ):
        if word[0] == "c":
            call: dict[str, object] = {
                "type": "tool_use",
                "id": word[1],
                "name": "Read",
                "input": {},
            }
            add("assistant", [call], message, "tool_use")
        else:
            add("user", [{"type": "tool_result", "tool_use_id": word[1], "content": word[1]}])
    add("assistant", [{"type": "text", "text": "Done"}], "last", "end_turn")
    _ = path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    context = load_claude_context(home, workspace, _SESSION, (_KEY,))
    assert context is not None
    outcome = read_claude_turn_reply_with_work(context, input_id, _KEY, project_reply="\n".join)
    assert outcome is not None
    names = {work_item_id("tool_call", n): f"c{n}" for n in "12345"} | {
        work_item_id("tool_call_output", n): f"o{n}" for n in "12345"
    }
    assert [names[step.item_id] for step in outcome[1] if step.item_id in names] == (
        ["c1", "c2", "c3", "o1", "o2", "o3", "c4", "c5", "o4", "o5"]
    )


def test_a_codex_record_shows_calls_that_ran_together_before_their_outputs(tmp_path: Path) -> None:
    def event(kind: str, **payload: object) -> dict[str, object]:
        named = {"type": kind, "turn_id": _TURN, "root_turn_id": _TURN, "thread_id": _SESSION}
        return {
            "type": "event_msg",
            "timestamp": "2026-12-12T00:00:00Z",
            "payload": {**named, **payload},
        }

    def item(began: int, ended: int, **fields: object) -> dict[str, object]:
        start = 1797033600000
        return event(
            "item_completed",
            started_at_ms=start + began,
            completed_at_ms=start + ended,
            item=fields,
        )

    def ran(name: str, began: int, ended: int) -> dict[str, object]:
        return item(
            began,
            ended,
            type="CommandExecution",
            id=name,
            command=["cat", name],
            process_id=name,
            parsed_cmd=[],
            source="agent",
            cwd="/work",
            status="completed",
            exit_code=0,
            duration={"secs": 0, "nanos": (ended - began) * 1_000_000},
            aggregated_output=name,
        )

    source = {"turn_id": _TURN, "root_turn_id": _TURN, "parent_turn_id": None, "turn_trigger": None}
    text = [{"type": "text", "text": "go"}]
    reply = [{"type": "Text", "text": "Done"}]
    rows = [
        {"type": "session_meta", "timestamp": "2026-12-12T00:00:00Z", "payload": {"id": _SESSION}},
        event("task_started", turn_attribution=source),
        item(0, 0, type="UserMessage", id="input", client_id=_KEY, content=text),
        # A row is written when its command ends: 2 and 3 ended before 1, which began first.
        ran("2", 11, 20),
        ran("3", 12, 30),
        ran("1", 10, 40),
        # Two commands one after the other.
        ran("4", 40, 50),
        ran("5", 50, 60),
        item(70, 70, type="AgentMessage", id="reply", phase="final_answer", content=reply),
        event("task_complete", last_agent_message="Done"),
    ]
    path = tmp_path / "sessions/2026/12/12" / f"rollout-local-{_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    analysis, scan = scan_codex_record(
        tmp_path, _SESSION, (_KEY,), now=utc_now(), writer_alive=False
    )
    assert analysis is not None and not scan.gaps
    outcome = read_codex_turn_reply_with_work(analysis, _TURN, _KEY, public_text=str)
    assert outcome is not None
    names = {work_item_id("tool_call", n): f"c{n}" for n in "12345"} | {
        work_item_id("tool_call_output", n): f"o{n}" for n in "12345"
    }
    assert [names[step.item_id] for step in outcome[1] if step.item_id in names] == (
        ["c1", "c2", "c3", "o1", "o2", "o3", "c4", "o4", "c5", "o5"]
    )
