"""Rows and steps in the shapes of the Antigravity record and its steps endpoint."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from pydantic import TypeAdapter

from base.api_contracts.external_bridge.wire import BridgePayload
from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva_meta_harness.external_bridge.core.antigravity_record import (
    AntigravityRecord,
    KnownInputs,
)

# Every key that a USER_INPUT row of a real record can have. None of them names the sender.
INPUT_ROW_KEYS = frozenset(
    {"content", "created_at", "media", "source", "status", "step_index", "type"}
)
_AT = "2026-12-20T08:00:00Z"
_BODY: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])


def input_row(
    step_index: int,
    text: str,
    *,
    created_at: str = _AT,
    media: Sequence[Mapping[str, str]] = (),
) -> dict[str, object]:
    row: dict[str, object] = {
        "step_index": step_index,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": created_at,
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }
    if media:
        row["media"] = list(media)
    return row


def planner_row(
    step_index: int, text: str = "Done.", *, created_at: str = _AT
) -> dict[str, object]:
    return {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": created_at,
        "content": text,
        "tool_calls": [],
    }


def write_rows(record: Path, *rows: Mapping[str, object]) -> None:
    """Append rows. An input row with a key that the real file lacks is refused."""
    for row in rows:
        if row.get("type") == "USER_INPUT":
            assert set(row) <= INPUT_ROW_KEYS, sorted(set(row) - INPUT_ROW_KEYS)
    with record.open("a") as stream:
        _ = stream.write("".join(json.dumps(row) + "\n" for row in rows))


def input_step(message_id: str | None = None) -> dict[str, object]:
    return {
        "type": "CORTEX_STEP_TYPE_USER_INPUT",
        "status": "CORTEX_STEP_STATUS_DONE",
        "userInput": {} if message_id is None else {"clientMessageId": message_id},
    }


def planner_step(status: str = "CORTEX_STEP_STATUS_DONE") -> dict[str, object]:
    return {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "status": status}


def steps_from(steps: Sequence[object], body: Mapping[str, object]) -> dict[str, object]:
    """The answer of GetCascadeTrajectorySteps: every step from `stepOffset` on."""
    offset = body.get("stepOffset", 0)
    assert isinstance(offset, int)
    return {"steps": list(steps[offset:])}


def read_record(
    reader: AntigravityRecord,
    ids: Mapping[int, str] | None = None,
    *,
    live_planner_step: int | None = None,
) -> list[BridgePayload]:
    """Read with steps that cover the whole file."""
    return reader.read(
        inputs=KnownInputs(ids or {}, reader.size()), live_planner_step=live_planner_step
    )


@dataclass
class FakeApp:
    """The app's RPC surface and the record that it writes for one Cascade."""

    record: Path
    cascade: str
    steps: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    # Messages accepted and not yet taken into the conversation.
    queued: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    sent: list[str] = field(default_factory=list[str])
    offsets: list[int] = field(default_factory=list[int])
    hold: bool = False
    steps_fail: bool = False
    # Take the queued messages in right after the next steps answer is built.
    take_after_steps: bool = False

    def take(self, text: str, message_id: str | None = None) -> None:
        """An input enters the conversation and the model answers it."""
        index = len(self.steps)
        self.steps.extend((input_step(message_id), planner_step()))
        write_rows(self.record, input_row(index, text), planner_row(index + 1))

    def take_queued(self) -> None:
        for message_id, text in self.queued:
            self.take(text, message_id)
        self.queued.clear()

    def work(self, count: int) -> None:
        for _ in range(count):
            index = len(self.steps)
            self.steps.append(planner_step())
            write_rows(self.record, planner_row(index, f"Step {index}"))

    def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = _BODY.validate_json(request.content)
        if method == "GetAllCascadeTrajectories":
            summary = {"status": "CASCADE_RUN_STATUS_IDLE", "stepCount": len(self.steps)}
            return httpx.Response(200, json={"trajectorySummaries": {self.cascade: summary}})
        if method == "GetCascadeTrajectorySteps":
            if self.steps_fail:
                return httpx.Response(503)
            offset = body.get("stepOffset", 0)
            assert isinstance(offset, int)
            self.offsets.append(offset)
            answer = steps_from(self.steps, body)
            if self.take_after_steps:
                self.take_after_steps = False
                self.take_queued()
            return httpx.Response(200, json=answer)
        assert method == "SendUserCascadeMessage"
        message_id, items = body["clientMessageId"], body["items"]
        assert isinstance(message_id, str)
        assert is_object_list(items)
        (item,) = items
        assert is_object_dict(item)
        self.sent.append(message_id)
        self.queued.append((message_id, str(item["text"])))
        if not self.hold:
            self.take_queued()
        return httpx.Response(200, json={})
