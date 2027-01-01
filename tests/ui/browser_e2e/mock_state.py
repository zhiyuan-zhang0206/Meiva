"""Deterministic in-memory cluster state and workspace fixtures for browser E2E tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import JsonValue

from base.agents.messages.envelope import REPLY_SOURCE
from base.api_contracts.conversation.chat.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ChatViewWrite,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from base.api_contracts.conversation.chat.user_delivery import AgentStepsSnapshot, StepItem
from base.api_contracts.conversation.questions.ask import AnswerQuestions, QuestionResult
from base.api_contracts.conversation.questions.open_question import PendingQuestion
from base.api_contracts.conversation.timeline.timeline_v4 import QuestionsStepsFrame
from base.api_contracts.harness.values import QuestionSpec, answer_reply
from base.api_contracts.host.agents.create_agent import CreateAgentResult, CreateAgentSubmission
from base.api_contracts.runtime.execution.idempotency import (
    BROWSER_SEND_PREFIX,
    USER_SEND_OPERATION_PREFIX,
)
from base.host.boundary.json_values import is_object_list

from .attachment_store import AttachmentStore
from .fixture_files import (
    CHART_PNG_PATH,
    CHART_PNG_SIZE,
    DIAGRAM_SVG_PATH,
    DIAGRAM_SVG_SIZE,
    MEDIA_ANCHOR_TEXT,
    SAMPLE_ATTACHMENT_ID,
    SAMPLE_ATTACHMENT_NAME,
    SAMPLE_ATTACHMENT_SIZE,
    sample_attachment_png_bytes,
)

IDLE_AGENT_ID = "0190a000-0000-7000-8000-000000000101"
BUSY_AGENT_ID = "0190a000-0000-7000-8000-000000000102"
FORKED_CHILD_ID = "0190a000-0000-7000-8000-000000000103"
SCHEDULED_CHILD_ID = "0190a000-0000-7000-8000-000000000104"
UNREAD_AGENT_ID = "0190a000-0000-7000-8000-000000000105"
CREATED_AGENT_ID = "0190a000-0000-7000-8000-000000000106"

IDLE_TEXT = "Ready for quoting checks."
BUSY_TEXT = "Currently running a turn."

NODE_ID = "local"

type StepStatus = Literal["pending", "in_progress", "done", "skipped", "paused"]
type FrameQueue = asyncio.Queue[str | None]
"""The frames one open stream has yet to send; None ends it."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(value: datetime | None = None) -> str:
    target = _utc_now() if value is None else value.astimezone(UTC)
    return target.strftime("%Y-%m-%dT%H:%M:%SZ")


def _roster_agent(
    *,
    agent: str,
    alias: str,
    label: str,
    working: bool,
    fork_source_agent: str | None = None,
) -> dict[str, object]:
    now = _iso_utc()
    return {
        "agent": agent,
        "harness": "codex",
        "node": NODE_ID,
        "capabilities": {
            "stop": working,
            "attachments": True,
            "workspace_files": True,
        },
        "alias": alias,
        "label": label,
        "status": "running" if working else "idling",
        "chat_view": {
            "hidden": False,
            "unread": False,
            "seen_seq": "1",
            "manual_unread_revision": None,
            "has_open_question": False,
        },
        "active_schedules": [],
        "host_model": {"model": "test-model", "reasoning_effort": "medium"},
        "context_usage": {"used_tokens": 1200, "window_tokens": 128000},
        "descendants": [],
        "shells": [],
        "active_shells_count": 0,
        "active_schedules_count": 0,
        "working": working,
        "active": working,
        "liveness": "working" if working else "idle",
        "active_descendants_count": 0,
        "parent": None,
        "kind": "cluster",
        "last_seen_at": now,
        "llm_model": "test-model",
        "reasoning_effort": "medium",
        "spawned_at": now,
        "moving_to": None,
        "nested_under": None,
        "fork_source_agent": fork_source_agent,
    }


def _seed_greeting(agent: str, text: str) -> dict[str, object]:
    now = _iso_utc()
    return {
        "seq": "1",
        "rev": "1",
        "item_id": f"{agent}:msg:1",
        "turn_id": f"turn-{agent[-3:]}-1",
        "parent_item_id": None,
        "kind": "assistant_message",
        "status": "completed",
        "note_type": None,
        "note_harness": None,
        "source": None,
        "show_timestamp": True,
        "payload": text,
        "body_state": "available",
        "created_at": now,
        "started_at": now,
        "ended_at": now,
        "inbox_id": None,
        "meta": {},
    }


def _active_turn(agent: str) -> str:
    return f"turn-{agent[-3:]}-active"


def _upsert_frame(item: dict[str, object], *, replay: bool = False) -> str:
    payload = {"type": "item_upsert", "rev": item["rev"], "item": item}
    if replay:
        payload["replay"] = True
    return f"event: item_upsert\ndata: {json.dumps(payload)}\n\n"


def _browser_send_id(operation_key: str) -> str | None:
    if not operation_key.startswith(USER_SEND_OPERATION_PREFIX):
        return None
    suffix = operation_key.removeprefix(USER_SEND_OPERATION_PREFIX)
    parts = suffix.split("-")
    if (
        len(parts) == 5
        and [len(part) for part in parts] == [8, 4, 4, 4, 12]
        and parts[2].startswith("4")
        and parts[3][0] in "89ab"
    ):
        return f"{BROWSER_SEND_PREFIX}{suffix}"
    return None


def _reply_block(question: PendingQuestion, result: QuestionResult) -> str:
    reply = (
        "Skipped by the user."
        if result.answer is None
        else answer_reply(question.question, result.answer)
    )
    return f'Re: question #{question.id} "{question.title}"\n\n{reply}'


@dataclass(slots=True)
class MockClusterState:
    """Mutable deterministic state shared between the ASGI proxy and E2E assertions."""

    workspace: Path
    home: Path
    agents: dict[str, dict[str, object]] = field(default_factory=dict)
    timelines: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    revs: dict[str, int] = field(default_factory=dict)
    inbox_seq: int = 0
    balance_refresh_calls: int = 0
    balance_refresh_status: Literal[200, 429] = 200
    fail_questions: bool = False
    fail_answers: bool = False
    fail_changes: bool = False
    """Whether the host is out of reach when an Agent is stopped, renamed, hidden or forked."""
    fail_sends: Literal["unreachable", "unconfirmed"] | None = None
    """How a send fails: before the host has the message, or only its answer after that."""
    quotes_lost: bool = False
    """Whether the messages that sends quote are gone from the host."""
    create_failure: str | None = None
    """Why the host refuses to create an Agent."""
    media_delay_ms: int = 0
    media_held: bool = False
    """While set, no image byte is served: the loading state lasts until the test ends it."""
    sign_in_required: bool = False
    """Whether pages come from a configured web origin, which signs in, or from this computer."""
    clock_offset_s: float = 0.0
    """How far the session clock runs ahead, so a session expires without waiting."""
    roster_seq: int = 0
    api_agents_calls: int = 0
    fork_requests: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    inbox_requests: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    open_questions: dict[str, list[PendingQuestion]] = field(default_factory=dict)
    answer_requests: list[tuple[str, str, AnswerQuestions]] = field(default_factory=list)
    create_requests: list[CreateAgentSubmission] = field(default_factory=list)
    cancel_requests: list[tuple[str, str]] = field(default_factory=list)
    steps: dict[str, AgentStepsSnapshot] = field(default_factory=dict)
    receipts: dict[str, dict[str, object]] = field(default_factory=dict)
    """The answer to each message the host holds, by operation key."""
    workspaces: dict[str, Path] = field(default_factory=dict)
    """The Agents with a workspace of their own; the others share `workspace`."""
    stream_requests: list[tuple[str, int | None]] = field(default_factory=list)
    """Each conversation stream opened, with the revision it goes on from."""
    roster_subscribers: set[FrameQueue] = field(default_factory=set)
    agent_subscribers: dict[str, set[FrameQueue]] = field(default_factory=dict)
    attachments: AttachmentStore = field(init=False)
    turn_started_at: str = ""
    """When the turn of every working Agent began: before anything a test sends."""
    loop: asyncio.AbstractEventLoop | None = None
    """The server's loop, which alone may touch the subscribers' queues."""

    def __post_init__(self) -> None:
        self.attachments = AttachmentStore(self.workspace.parent / "attachments")
        self.reset()

    def reset(self) -> None:
        self.agents = {
            IDLE_AGENT_ID: _roster_agent(
                agent=IDLE_AGENT_ID,
                alias="101",
                label="Idle Worker",
                working=False,
            ),
            BUSY_AGENT_ID: _roster_agent(
                agent=BUSY_AGENT_ID,
                alias="102",
                label="Busy Worker",
                working=True,
            ),
        }
        self.timelines = {
            IDLE_AGENT_ID: [_seed_greeting(IDLE_AGENT_ID, IDLE_TEXT)],
            BUSY_AGENT_ID: [_seed_greeting(BUSY_AGENT_ID, BUSY_TEXT)],
        }
        self.revs = {IDLE_AGENT_ID: 1, BUSY_AGENT_ID: 1}
        self.inbox_seq = 0
        self.balance_refresh_calls = 0
        self.balance_refresh_status = 200
        self.fail_questions = False
        self.fail_answers = False
        self.fail_changes = False
        self.fail_sends = None
        self.quotes_lost = False
        self.create_failure = None
        self.media_delay_ms = 0
        self.media_held = False
        self.sign_in_required = False
        self.clock_offset_s = 0.0
        self.roster_seq = len(self.agents)
        self.api_agents_calls = 0
        self.fork_requests.clear()
        self.inbox_requests.clear()
        self.open_questions.clear()
        self.answer_requests.clear()
        self.create_requests.clear()
        self.cancel_requests.clear()
        self.steps.clear()
        self.attachments.reset()
        self.turn_started_at = _iso_utc(_utc_now() - timedelta(minutes=5))
        self.receipts.clear()
        self.workspaces.clear()
        self.stream_requests.clear()

    def _push(self, queue: FrameQueue, frame: str | None) -> None:
        # A test changes the state from its own thread.
        assert self.loop is not None, "a page is subscribed, so the server runs"
        _ = self.loop.call_soon_threadsafe(queue.put_nowait, frame)

    def drop_streams(self) -> None:
        """End every open stream, as a host that restarts does; the pages open new ones."""
        for subscribers in (self.roster_subscribers, *self.agent_subscribers.values()):
            for queue in list(subscribers):
                subscribers.discard(queue)
                self._push(queue, None)

    def missed_frames(self, agent_id: str, after_rev: int) -> list[str]:
        """What a stream that goes on from `after_rev` has yet to say."""
        return [
            _upsert_frame(item, replay=True)
            for item in self.timelines.get(agent_id, [])
            if int(str(item["rev"])) > after_rev
        ]

    def workspace_of(self, agent_id: str) -> Path:
        return self.workspaces.get(agent_id, self.workspace)

    def give_workspace(self, agent_id: str, files: dict[str, str]) -> None:
        """Give one Agent a workspace that holds only `files`."""
        root = self.workspace.parent / f"workspace-{agent_id[-3:]}"
        shutil.rmtree(root, ignore_errors=True)
        for rel_path, body in files.items():
            target = root / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_text(body, encoding="utf-8")
        self.workspaces[agent_id] = root

    def seed_unread_agent(self) -> None:
        """Add an idle agent whose only message the user has not seen."""
        row = _roster_agent(
            agent=UNREAD_AGENT_ID, alias="105", label="Unread Worker", working=False
        )
        row["chat_view"] = ChatViewState(
            hidden=False,
            unread=True,
            seen_seq="0",
            manual_unread_revision=None,
            has_open_question=False,
        ).model_dump(mode="json")
        self.agents[UNREAD_AGENT_ID] = row
        self.timelines[UNREAD_AGENT_ID] = [
            _seed_greeting(UNREAD_AGENT_ID, "Finished while you were away.")
        ]
        self.revs[UNREAD_AGENT_ID] = 1

    def chat_view(self, agent_id: str) -> ChatViewState:
        return ChatViewState.model_validate(self.agents[agent_id]["chat_view"])

    def _set_chat_view(self, agent_id: str, view: ChatViewState) -> None:
        self.agents[agent_id]["chat_view"] = view.model_dump(mode="json")

    def write_chat_view(self, agent_id: str, command: ChatViewWrite) -> dict[str, object]:
        """Apply one view write the way the host does and publish the changed row."""
        view = self.chat_view(agent_id)
        seen, manual, hidden = view.seen_seq, view.manual_unread_revision, view.hidden
        head = str(len(self.timelines[agent_id]))
        match command:
            case SetChatVisibility():
                hidden = command.hidden
                if hidden:
                    seen, manual = head, None
            case AdvanceChatSeen():
                seen = str(max(int(seen), int(command.up_to_seq)))
            case MarkChatUnread():
                manual, hidden = str(self.roster_seq + 1), False
            case ClearChatUnread():
                manual = None if manual == command.observed_revision else manual
        view = ChatViewState(
            hidden=hidden,
            unread=manual is not None or int(head) > int(seen),
            seen_seq=seen,
            manual_unread_revision=manual,
            has_open_question=view.has_open_question,
        )
        self._set_chat_view(agent_id, view)
        self._publish_agent(agent_id)
        return {
            "agent": agent_id,
            "chat_view": view.model_dump(mode="json"),
            "applied": {"node": NODE_ID, "seq": self.roster_seq},
        }

    def ask(self, agent_id: str, question_id: int, title: str, question: QuestionSpec) -> None:
        """Open one question; a page that is already loaded learns of it on its next read."""
        self.open_questions.setdefault(agent_id, []).append(
            PendingQuestion(
                id=question_id, created_at=_utc_now(), title=title, content=None, question=question
            )
        )
        self._set_chat_view(
            agent_id, self.chat_view(agent_id).model_copy(update={"has_open_question": True})
        )

    def record_answers(
        self, agent_id: str, operation_key: str, body: AnswerQuestions
    ) -> dict[str, object] | None:
        """Settle the open set, or return None when it is not the one the user saw."""
        self.answer_requests.append((agent_id, operation_key, body))
        open_questions = self.open_questions.get(agent_id, [])
        results = {result.id: result for result in body.results}
        if [question.id for question in open_questions] != sorted(results):
            return None
        blocks = [_reply_block(question, results[question.id]) for question in open_questions]
        self.open_questions[agent_id] = []
        self._set_chat_view(
            agent_id, self.chat_view(agent_id).model_copy(update={"has_open_question": False})
        )
        self.inbox_seq += 1
        self._append_item(
            agent_id,
            {
                "item_id": f"{agent_id}:answer:{self.inbox_seq}",
                "kind": "system_note",
                "note_type": "question_answer",
                "source": REPLY_SOURCE,
                "payload": "\n\n".join(blocks),
            },
        )
        self._publish_agent(agent_id)
        return {
            "agent": agent_id,
            "operation_key": operation_key,
            "inbox_id": self.inbox_seq,
            "applied": {"node": NODE_ID, "seq": self.roster_seq},
        }

    def _publish_agent(self, agent_id: str) -> None:
        self.roster_seq += 1
        frame = self.roster_frame(reset=False, added=[self.agents[agent_id]])
        for queue in list(self.roster_subscribers):
            self._push(queue, frame)

    def _push_to_agent(self, agent_id: str, frame: str) -> None:
        for queue in list(self.agent_subscribers.get(agent_id, ())):
            self._push(queue, frame)

    def change_row(self, agent_id: str, **fields: object) -> None:
        """Change what the list says of one Agent and publish the row."""
        self.agents[agent_id].update(fields)
        self._publish_agent(agent_id)

    def change_label(self, agent_id: str, label: str) -> dict[str, object]:
        self.change_row(agent_id, label=label or None)
        return {
            "agent": agent_id,
            "label": label or None,
            "applied": {"node": NODE_ID, "seq": self.roster_seq},
        }

    def finish_turn(self, agent_id: str, *, reply: str | None = None) -> None:
        """End the turn and deliver its recorded reply in a replay batch when present."""
        if reply is not None:
            previous = self.revs[agent_id]
            self.say(agent_id, reply, publish=False)
            self.read_inbox(agent_id, publish=False)
            for frame in self.missed_frames(agent_id, previous):
                self._push_to_agent(agent_id, frame)
        capabilities = {"stop": False, "attachments": True, "workspace_files": True}
        self.change_row(
            agent_id,
            working=False,
            active=False,
            status="idling",
            liveness="idle",
            capabilities=capabilities,
        )
        self._push_to_agent(agent_id, self.run_state_frame(agent_id))

    def read_inbox(self, agent_id: str, *, publish: bool = True) -> None:
        """The running turn reads the messages that waited for it."""
        for item in self.timelines[agent_id]:
            if item["status"] != "pending":
                continue
            self.revs[agent_id] += 1
            item.update(
                status="completed", rev=str(self.revs[agent_id]), turn_id=_active_turn(agent_id)
            )
            if publish:
                self._push_to_agent(agent_id, _upsert_frame(item))

    def set_steps(self, agent_id: str, goal: str, steps: dict[str, StepStatus]) -> None:
        now = _utc_now()
        self.steps[agent_id] = AgentStepsSnapshot(
            goal=goal,
            steps=[
                StepItem(title=title, status=status, status_changed_at=now)
                for title, status in steps.items()
            ],
            updated_at=now,
        )
        self._push_to_agent(agent_id, self.questions_steps_frame(agent_id))

    def steps_of(self, agent_id: str) -> AgentStepsSnapshot:
        none = AgentStepsSnapshot(goal=None, steps=[], updated_at=None)
        return self.steps.get(agent_id, none)

    def questions_steps_frame(self, agent_id: str) -> str:
        frame = QuestionsStepsFrame(
            open_question_ids=[question.id for question in self.open_questions.get(agent_id, [])],
            steps_updated_at=self.steps_of(agent_id).updated_at,
        )
        return f"event: questions_steps\ndata: {frame.model_dump_json()}\n\n"

    def show_reply_preview(self, agent_id: str, text: str) -> None:
        """Send a draft through the live stream while leaving the record untouched."""
        turn = _active_turn(agent_id)
        item = _seed_greeting(agent_id, text)
        item.update(
            item_id=f"preview:{turn}:reply",
            seq=str((1 << 63) - (1 << 32)),
            turn_id=turn,
            status="streaming",
            ended_at=None,
            show_timestamp=False,
        )
        self._push_to_agent(agent_id, _upsert_frame(item))

    def say(self, agent_id: str, text: str, *, publish: bool = True) -> None:
        """The Agent writes one more message."""
        fields: dict[str, object] = {
            "item_id": f"{agent_id}:said:{len(self.timelines[agent_id]) + 1}",
            "kind": "assistant_message",
            "inbox_id": None,
            "payload": text,
        }
        self._append_item(agent_id, fields, publish=publish)

    def _append_item(
        self, agent_id: str, fields: dict[str, object], *, publish: bool = True
    ) -> None:
        """Append one row to the timeline and send it to the open pages."""
        items = self.timelines.setdefault(agent_id, [])
        rev_num = self.revs.get(agent_id, 0) + 1
        self.revs[agent_id] = rev_num
        rev = str(rev_num)
        now = _iso_utc()
        item: dict[str, object] = {
            "seq": str(len(items) + 1),
            "rev": rev,
            "turn_id": f"turn-user-{self.inbox_seq}",
            "parent_item_id": None,
            "status": "completed",
            "note_type": None,
            "note_harness": None,
            "source": None,
            "show_timestamp": True,
            "body_state": "available",
            "created_at": now,
            "started_at": now,
            "ended_at": now,
            "inbox_id": self.inbox_seq,
            "meta": {},
            **fields,
        }
        items.append(item)
        if not publish:
            return
        self._push_to_agent(agent_id, _upsert_frame(item))

    def seed_media_timeline(self, agent_id: str = IDLE_AGENT_ID) -> str:
        """Append a deterministic message with workspace raster/SVG images and an inline PNG attachment."""
        items = self.timelines.setdefault(agent_id, [])
        seq = str(len(items) + 1)
        rev_num = self.revs.get(agent_id, 0) + 1
        self.revs[agent_id] = rev_num
        rev = str(rev_num)
        now = _iso_utc()
        item_id = f"{agent_id}:msg:media:{rev}"
        png_bytes = sample_attachment_png_bytes()
        item: dict[str, object] = {
            "seq": seq,
            "rev": rev,
            "item_id": item_id,
            "turn_id": f"turn-media-{rev}",
            "parent_item_id": None,
            "kind": "assistant_message",
            "status": "completed",
            "note_type": None,
            "note_harness": None,
            "source": None,
            "show_timestamp": True,
            "payload": (
                "Generated visual fixtures:\n\n"
                f"![Sample chart](./{CHART_PNG_PATH})\n\n"
                f"![Sample diagram](./{DIAGRAM_SVG_PATH})\n\n"
                f"{MEDIA_ANCHOR_TEXT}"
            ),
            "body_state": "available",
            "created_at": now,
            "started_at": now,
            "ended_at": now,
            "inbox_id": None,
            "meta": {
                "markdown_image_dimensions": {
                    f"./{CHART_PNG_PATH}": {
                        "width": CHART_PNG_SIZE[0],
                        "height": CHART_PNG_SIZE[1],
                    },
                    f"./{DIAGRAM_SVG_PATH}": {
                        "width": DIAGRAM_SVG_SIZE[0],
                        "height": DIAGRAM_SVG_SIZE[1],
                    },
                },
                "files": [
                    {
                        "name": SAMPLE_ATTACHMENT_NAME,
                        "size": len(png_bytes),
                        "content_type": "image/png",
                        "url": f"host-attachment:{agent_id}:{SAMPLE_ATTACHMENT_ID}",
                        "width": SAMPLE_ATTACHMENT_SIZE[0],
                        "height": SAMPLE_ATTACHMENT_SIZE[1],
                    }
                ],
            },
        }
        items.append(item)
        return item_id

    def roster_frame(self, *, reset: bool, added: list[dict[str, object]] | None = None) -> str:
        payload = {
            "type": "roster",
            "reset": reset,
            "agents": list(self.agents.values()) if reset else (added or []),
            "removed": [],
            "unavailable_hosts": [],
            "pending_hosts": [],
            "hosts": {NODE_ID: {"seq": self.roster_seq, "release": "e2e-test"}},
        }
        return f"data: {json.dumps(payload)}\n\n"

    def run_state_frame(self, agent_id: str) -> str:
        row = self.agents.get(agent_id)
        working = bool(row and row.get("working"))
        payload = {
            "type": "run_state",
            "run_status": "running" if working else "idle",
            "active_turn_id": _active_turn(agent_id) if working else None,
            "turn_started_at": self.turn_started_at if working else None,
            "replay_head_rev": str(self.revs.get(agent_id, 0)),
            "preview_turn_ids": [_active_turn(agent_id)] if working else [],
        }
        return f"event: run_state\ndata: {json.dumps(payload)}\n\n"

    def timeline_page(self, agent_id: str) -> dict[str, object]:
        items = self.timelines.get(agent_id, [])
        row = self.agents.get(agent_id)
        working = bool(row and row.get("working"))
        head_seq = items[-1]["seq"] if items else "0"
        head_rev = str(self.revs.get(agent_id, 0))
        return {
            "head_seq": head_seq,
            "head_rev": head_rev,
            "items": items,
            "next_before_seq": None,
            "next_after_seq": None,
            "active_turn_id": _active_turn(agent_id) if working else None,
            "run_status": "running" if working else "idle",
            "turn_started_at": self.turn_started_at if working else None,
            "server_now": _iso_utc(),
        }

    def answer_send(self, agent_id: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """Take one message the way the host does: once for each operation key."""
        self.inbox_requests.append((agent_id, body))
        if self.fail_sends == "unreachable":
            return 503, {"error": "user peer unavailable"}
        receipt = self.receipts.get(str(body.get("operation_key")))
        if receipt is not None:
            return 200, {**receipt, "inserted": False}
        if body.get("quote") is not None and self.quotes_lost:
            return 409, {
                "code": "quote_unavailable",
                "error": "The quoted message is unavailable",
            }
        receipt = self._store_message(agent_id, body)
        self.receipts[str(receipt["operation_key"])] = receipt
        if self.fail_sends == "unconfirmed":
            message = "user peer unavailable; operation outcome may be unconfirmed"
            return 503, {"error": message}
        return 200, receipt

    def _store_message(self, agent_id: str, body: dict[str, object]) -> dict[str, object]:
        self.inbox_seq += 1
        operation_key = str(body.get("operation_key", f"op-{self.inbox_seq}"))
        content = str(body.get("content", ""))
        raw_quote = body.get("quote")
        meta: dict[str, object] = {}
        if isinstance(raw_quote, dict):
            meta["quote"] = raw_quote
        attachment_ids = body.get("attachment_ids")
        infos: list[JsonValue] = []
        if is_object_list(attachment_ids):
            infos = self.attachments.claim(agent_id, [UUID(str(key)) for key in attachment_ids])
            meta["attachments"] = infos
        send_id = _browser_send_id(operation_key)
        if send_id is not None:
            meta["browser_send_id"] = send_id
        working = self.agents[agent_id]["working"] is True
        # A host that is cut off holds the message, and its row waits for the next stream.
        self._append_item(
            agent_id,
            {
                "item_id": f"{agent_id}:user:{self.inbox_seq}",
                "kind": "user_message",
                "payload": content,
                "meta": meta,
                # A running turn reads the message at its next tool call.
                "status": "pending" if working else "completed",
                "turn_id": None if working else f"turn-user-{self.inbox_seq}",
            },
            publish=self.fail_sends is None,
        )
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return {
            "agent": agent_id,
            "operation_key": operation_key,
            "digest": digest,
            "inbox_id": self.inbox_seq,
            "inbox_operation_id": f"inbox-op-{self.inbox_seq}",
            "inserted": True,
            **({"attachment_payload": json.dumps({"attachments": infos})} if infos else {}),
        }

    def record_fork(self, source_id: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        self.fork_requests.append((source_id, body))
        if self.fail_changes:
            return 503, {"error": "user peer unavailable"}
        source = self.agents.get(source_id)
        working = bool(source and source.get("working"))
        raw_label = body.get("label")
        label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else "Forked"
        if working:
            return 202, {
                "agent": SCHEDULED_CHILD_ID,
                "alias": "104",
                "node": NODE_ID,
                "harness": "codex",
                "model": "test-model",
                "reasoning_effort": "medium",
                "label": label,
                "fork_source_agent": source_id,
                "status": "scheduled",
            }
        child = _roster_agent(
            agent=FORKED_CHILD_ID,
            alias="103",
            label=label,
            working=False,
            fork_source_agent=source_id,
        )
        self.agents[FORKED_CHILD_ID] = child
        self.timelines[FORKED_CHILD_ID] = [
            _seed_greeting(FORKED_CHILD_ID, f"Forked session: {label}.")
        ]
        self.revs[FORKED_CHILD_ID] = 1
        self._publish_agent(FORKED_CHILD_ID)
        return 201, {
            "agent": FORKED_CHILD_ID,
            "alias": "103",
            "node": NODE_ID,
            "harness": "codex",
            "model": "test-model",
            "reasoning_effort": "medium",
            "label": label,
            "fork_source_agent": source_id,
            "status": "forked",
        }

    def create_agent(self, submission: CreateAgentSubmission) -> CreateAgentResult | None:
        """Create the Agent and show it in the list, or return None when the host refuses."""
        self.create_requests.append(submission)
        if self.create_failure is not None:
            return None
        label = submission.label or None
        row = _roster_agent(
            agent=CREATED_AGENT_ID, alias="106", label=submission.label, working=False
        )
        row.update(
            label=label,
            harness=submission.harness.value,
            llm_model=submission.model,
            reasoning_effort=submission.reasoning_effort,
        )
        self.agents[CREATED_AGENT_ID] = row
        self.timelines[CREATED_AGENT_ID] = []
        self.revs[CREATED_AGENT_ID] = 0
        self._publish_agent(CREATED_AGENT_ID)
        return CreateAgentResult(
            agent=UUID(CREATED_AGENT_ID),
            alias=106,
            node=submission.machine,
            harness=submission.harness,
            model=submission.model,
            reasoning_effort=submission.reasoning_effort,
            label=label,
        )

    def balances_payload(self) -> dict[str, object]:
        now = _utc_now()
        return {
            "observed_at": _iso_utc(now),
            "entries": [
                {
                    "account": "default",
                    "provider": "codex",
                    "node": NODE_ID,
                    "observed_at": _iso_utc(now - timedelta(minutes=2)),
                    "expires_at": _iso_utc(now + timedelta(hours=1)),
                    "windows": [
                        {
                            "group": "default",
                            "name": "primary",
                            "remaining_percent": 72.5,
                            "duration_minutes": 300,
                            "resets_at": _iso_utc(now + timedelta(hours=3)),
                        }
                    ],
                }
            ],
            "unavailable_hosts": [],
        }

    def usage_payload(self, hours: int) -> dict[str, object]:
        now = _utc_now()
        return {
            "unavailable_hosts": [],
            "scope": "live_host_usage",
            "node": NODE_ID,
            "as_of": _iso_utc(now),
            "window_hours": hours,
            "recording_since": _iso_utc(now - timedelta(days=30)),
            "activity": {
                "agents": len(self.agents),
                "started": 5,
                "completed": 4,
                "failed": 0,
            },
            "running": sum(1 for row in self.agents.values() if row.get("working")),
            "tokens": {
                "input": 12000,
                "output": 3000,
                "cache_read": 6000,
                "cache_hit_pct": 50.0,
            },
            "cost_usd": 0.42,
            "subscription_cost_usd": 0.0,
            "openai_cost_usd": 0.42,
            "anthropic_cost_usd": 0.0,
            "google_cost_usd": 0.0,
            "attention": {
                "switches": 3,
                "looks": 4,
                "glances": 1,
                "looks_without_message": 1,
                "focused_seconds": 120.0,
                "mean_look_seconds": 30.0,
                "quiet_seconds": 0.0,
                "messages": 2,
            },
        }
