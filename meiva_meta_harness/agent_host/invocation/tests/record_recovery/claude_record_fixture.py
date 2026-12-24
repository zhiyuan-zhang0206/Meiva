"""An Agent whose turns are in a Claude session record on disk, and the Host that reads it."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid5

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind
from base.clock.tests.fakes import system_clock
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_driver import HostDrivers
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.to_user.delivery.read_state import (
    read_state,
)

SESSION = "00000000-0000-4000-b000-00000000f028"


def record_time() -> datetime:
    return datetime(2026, 12, 16, tzinfo=UTC)


class QueuedLane:
    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.loop = asyncio.get_running_loop()

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        _ = self.loop.call_soon_threadsafe(self.event.set)


def record_host(path: Path, wake: QueuedLane) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(exist_ok=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, wake)
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    return writes


def from_peer(text: str) -> InboundRequest:
    return InboundRequest(
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), InboxKind.PEER, text
    )


def from_user(text: str) -> InboundRequest:
    return InboundRequest(
        AGENT, OriginPrincipal("user:fixture"), OperationKey(text), InboxKind.USER, text
    )


def record_row(
    kind: str,
    uuid: str,
    parent: str | None,
    content: object,
    *,
    message_id: str,
    stop_reason: str | None = None,
    block: int = 0,
    at: datetime | None = None,
) -> dict[str, object]:
    stamp = (at or record_time()).isoformat()
    common = {"sessionId": SESSION, "isSidechain": False, "timestamp": stamp}
    message: dict[str, object] = {
        "role": "assistant" if kind == "assistant" else "user",
        "content": content,
    }
    if kind == "assistant":
        message |= {
            "id": message_id,
            "model": "claude-fixture",
            "stop_reason": stop_reason,
        }
    row: dict[str, object] = {
        **common,
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "message": message,
    }
    if kind == "assistant":
        row["apiBlockIndex"] = block
    return row


def write_turn(
    path: Path,
    input_key: str,
    text: str,
    *,
    closed: bool = True,
    marker: str = f"{DISPLAY_TO_USER}\n",
    at: datetime | None = None,
) -> None:
    input_id = key_uuid(input_key)
    rows: list[dict[str, object]] = [
        record_row("user", input_id, None, [{"type": "text", "text": text}], message_id="", at=at)
    ]
    if closed:
        final_id, end_id = (str(uuid5(UUID(input_id), suffix)) for suffix in ("final", "end"))
        message_id = f"msg_{final_id}"
        rows.extend(
            (
                record_row(
                    "assistant",
                    final_id,
                    input_id,
                    [{"type": "text", "text": f"{marker}{text} reply"}],
                    message_id=message_id,
                    at=at,
                ),
                record_row(
                    "assistant",
                    end_id,
                    final_id,
                    [{"type": "thinking", "thinking": "private"}],
                    message_id=message_id,
                    stop_reason="end_turn",
                    block=1,
                    at=at,
                ),
            )
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")


def record_driver(writes: HostLocalWrites, config: HostHarnessConfig) -> HostDrivers:
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    return external_driver(writes, clock, adapter, config)


async def recover(writes: HostLocalWrites, config: HostHarnessConfig) -> frozenset[int]:
    """What a lane does first: settle what the previous Host left, and then show what is missing."""
    driver = record_driver(writes, config)
    undecided = await driver.startup(AGENT)
    _ = await driver.catch_up(AGENT, lambda: False)
    return undecided


def running_driver(writes: HostLocalWrites, config: HostHarnessConfig) -> HostDrivers:
    """The driver of the Host process that gave the session every input so far."""
    driver = record_driver(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, AGENT, after_id=0, limit=100)
    driver.given[AGENT] = {fact.receipt.inbox_id for fact in facts}
    return driver


async def project_own(writes: HostLocalWrites, config: HostHarnessConfig) -> None:
    """What the Host process that ran the turns does after them."""
    driver = running_driver(writes, config)
    _ = await driver.startup(AGENT)
    _ = await driver.catch_up(AGENT, lambda: False)


def record_config(home: Path) -> HostHarnessConfig:
    provider, workspace = home / "claude", home / "workspace"
    provider.mkdir()
    workspace.mkdir()
    return HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        {"HOME": str(home)},
        home / "never-launch",
        provider,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )


def record_path(config: HostHarnessConfig) -> Path:
    return project_record_path(config.provider_home, config.workspace, SESSION)


def accept_batch(writes: HostLocalWrites, request: InboundRequest) -> tuple[int, str]:
    inbox_id = writes.accept(request).receipt.inbox_id
    return inbox_id, take_batch(writes, inbox_id)


def take_batch(writes: HostLocalWrites, *inbox_ids: int) -> str:
    """The key of the turn that takes these messages."""
    key = combined_input_key(AGENT, inbox_ids)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(
            conn, key, inbox_ids, agent=AGENT, created_at=record_time().isoformat()
        )
        for inbox_id in inbox_ids:
            _ = TimelineStoreV4().mark_inbox_completed(conn, inbox_id, promote_to_tail=True)
    return key


def said(writes: HostLocalWrites, *, unread: bool = False) -> list[str]:
    """The messages of the chat in order, or only the ones the user has not read."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        seen = read_state(conn).seen_seq if unread else 0
        rows = TimelineStoreV4().read_page(conn, limit=20).items
    kinds = {TimelineItemKind.USER_MESSAGE, TimelineItemKind.ASSISTANT_MESSAGE}
    return [
        row.payload.removeprefix(f"{DISPLAY_TO_USER}\n")
        for row in rows
        if row.kind in kinds and int(row.seq) > seen
    ]
