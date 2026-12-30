"""A DeliveryService over a real agent.db, driven by a session whose events the test sends."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.harness.arp.commands import SteerCommand, TextBlock
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    InputInContext,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Deadline
from base.lm.harness.cancel import CancelReport
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundWork
from mmhr.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
    Terminal,
)
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.tests.ids import AGENT, CLUSTER
from mmhr.domain.upload_delivery.host_attachments import (
    CHUNK_BYTES,
    AttachmentPart,
    attachment_info,
    claim_chat_attachments,
    stage_attachment,
    stored_file,
)
from mmhr.storage.schemas.agent import AGENT_DB

# How long a test waits for the delivery before it counts as stuck. One test can start a real CLI
# several times in a row, and on a busy machine each start takes seconds.
WAIT_S = 60.0


class QueuedWake:
    def __init__(self, wake: asyncio.Event) -> None:
        self._wake = wake
        self._loop = asyncio.get_running_loop()

    def wake(self, agent: UUID) -> None:
        del agent
        _ = self._loop.call_soon_threadsafe(self._wake.set)


def delivery_writes(root: Path, wake: asyncio.Event) -> HostLocalWrites:
    host_dir = root / "host"
    (host_dir / str(AGENT)).mkdir(parents=True)
    node = HostLocalNode(
        host_dir,
        host_dir / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        2,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, QueuedWake(wake))
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    return writes


def accept(writes: HostLocalWrites, text: str, delivery: InboxDelivery) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            InboxKind.USER,
            text,
            delivery=delivery,
        )
    ).receipt.inbox_id


def accept_with_files(
    writes: HostLocalWrites, files: Mapping[str, bytes], *, agent: UUID = AGENT
) -> int:
    """Accept a message with these files, staging each file in `CHUNK_BYTES` windows."""
    ids = tuple(uuid4() for _ in files)
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        for file_id, (name, data) in zip(ids, files.items(), strict=True):
            digest = sha256(data).hexdigest()
            for offset in range(0, len(data), CHUNK_BYTES):
                chunk = data[offset : offset + CHUNK_BYTES]
                part = AttachmentPart(
                    agent=agent,
                    id=file_id,
                    mode="stage",
                    name=name,
                    sha256=digest,
                    size=len(data),
                    offset=offset,
                    data=base64.b64encode(chunk).decode(),
                )
                assert stage_attachment(conn, part) == offset + len(chunk)
        stored = [stored_file(conn, file_id) for file_id in ids]
        claim_chat_attachments(conn, stored)
        infos = [attachment_info(file).model_dump(mode="json") for file in stored]
    request = InboundRequest(
        agent,
        OriginPrincipal("user:fixture"),
        OperationKey("files"),
        InboxKind.USER,
        "Look",
        json.dumps({"attachments": infos}),
    )
    return writes.accept(request).receipt.inbox_id


async def wait_found[T](look: Callable[[], T | None], message: str) -> T:
    """What `look` finds, once it is not None; fails with `message` after `WAIT_S`."""
    deadline = Deadline.after(SYSTEM_TIMERS, WAIT_S)
    while True:
        over = deadline.left() is None
        found = look()
        if found is not None:
            return found
        if over:
            raise AssertionError(f"after {WAIT_S:g}s: {message}")
        await asyncio.sleep(0.02)


async def wait_for(predicate: Callable[[], bool], message: str) -> None:
    _ = await wait_found(lambda: predicate() or None, message)


async def wait_turn(
    writes: HostLocalWrites, inbox_id: int, *, status: ProjectedTurnStatus | None = None
) -> ProjectedTurn:
    def look() -> ProjectedTurn | None:
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            turn = read_projected_turn_for_inbox(conn, inbox_id)
        if turn is None or not turn.published or (status is not None and turn.status is not status):
            return None
        return turn

    return await wait_found(look, f"inbox #{inbox_id} was not projected and published")


class GapSession:
    harness: str = Harness.ANTIGRAVITY.value

    def __init__(self) -> None:
        self._events: asyncio.Queue[ArpEvent | None] = asyncio.Queue()
        self.delivered_keys: list[str] = []

    @property
    def generation(self) -> int:
        return 0

    async def start(self, *, resume: str | None = None) -> None:
        del resume

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self.delivered_keys.extend(entry.key for entry in inputs)
        await self._events.put(
            TurnStarted(
                turn_id="agy:gap-1",
                generation=0,
                origin=TurnOrigin.INPUT,
                keys=tuple(entry.key for entry in inputs),
            )
        )

    async def confirm_in_context(self, turn_id: str, keys: Sequence[str]) -> None:
        for key in keys:
            await self._events.put(InputInContext(key=key, turn_id=turn_id, generation=0))

    async def steer(self, command: SteerCommand) -> bool:
        del command
        return True

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        await self._events.put(TurnFaulted(turn_id=turn_id or "agy:gap-1", error="interrupted"))
        return CancelReport(turn_id or "agy:gap-1", 0.0, True, (), (), 0.0, None, None)

    async def compact(self) -> None:
        return None

    def context_usage(self) -> ContextUsage | None:
        return None

    async def close(self, *, reason: str = "closed") -> None:
        del reason

    def background_work(self) -> BackgroundWork:
        return BackgroundWork(())

    def push_eof(self) -> None:
        self._events.put_nowait(None)

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        while (event := await self._events.get()) is not None:
            yield event


class GapDriver:
    def __init__(self, session: GapSession) -> None:
        self._session = session
        self.projected = False
        self.withdrawn: list[str] = []

    async def startup(self, agent: UUID) -> frozenset[int]:
        del agent
        return frozenset()

    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        del agent, publishing
        return False

    async def decide(self, agent: UUID, undecided: frozenset[int]) -> RecordDrain:
        del agent
        return RecordDrain(frozenset(), undecided=undecided)

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        del agent, first
        return self._session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        del agent, session
        return HarnessInput(batch.key, (TextBlock("prompt"),))

    def session_identity(self, session: HarnessSession) -> str:
        del session
        return "session"

    async def broken_by_update(self, session: HarnessSession) -> bool:
        del session
        return False

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        del session
        self.withdrawn.append(key)

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        del agent, session, event
        return False

    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        del agent, session, terminal
        self.projected = True
        if writer_alive:
            raise ValueError("unreadable record")
        members = frozenset(fact.receipt.inbox_id for batch in submitted for fact in batch.members)
        return RecordDrain(frozenset(), uncertain=members)

    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None:
        del agent, session, keys

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        del agent, session, reason
        self._session.push_eof()

    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool:
        _ = await session.interrupt(turn_id=turn_id)
        return True

    async def kill_harness(self, agent: UUID) -> None:
        del agent


class OrderDriver(GapDriver):
    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        del agent, session, writer_alive, terminal, submitted
        self.projected = True
        return RecordDrain(frozenset())
