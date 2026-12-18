"""One durable app send slot for an ordinary Antigravity inbox."""

import asyncio
import fcntl
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from base.api_contracts.live_chat import AttachedRunStatus
from base.host.atomic_io import fsync_parent, write_text_atomic
from base.lm.harness.antigravity.rpc import AgyPreSubmitError

from .mcp_client import McpRpcError, McpStreamableClient

_log = logging.getLogger(__name__)
_PAGE_SIZE = 50
_ADMISSION_WAIT_S = 55
_ADMISSION_POLL_S = 1
type ReadStatus = Callable[[], Awaitable[AttachedRunStatus]]


class _InboxItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: int = Field(gt=0)
    operation_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    content: str = Field(min_length=1)


class SendSlot(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    binding_id: str
    inbox_id: int = Field(gt=0)
    native_key: str
    cascade_id: str
    phase: Literal["submitting", "accepted"]


class AdmissionUncertainError(RuntimeError):
    """A possible app write waits for its native witness or operator settlement."""


@contextmanager
def _exclusive(path: Path) -> Generator[None]:
    with path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@dataclass(slots=True)
class AttachedSender:
    mcp: McpStreamableClient
    slot_path: Path
    lock_path: Path
    send: Callable[[str, str], Awaitable[object]]
    witnessed: Callable[[str], Awaitable[bool]]
    admission_wait_s: float = field(default=_ADMISSION_WAIT_S, kw_only=True)

    def _binding(self) -> str:
        binding = self.mcp.binding_id
        if not binding:
            raise ValueError("The attached sender requires a binding")
        return binding

    def _cascade(self) -> str:
        cascade = self.mcp.cascade_id
        if not cascade:
            raise ValueError("The attached sender requires a Cascade")
        return cascade

    def _save(self, slot: SendSlot) -> None:
        write_text_atomic(self.slot_path, slot.model_dump_json(), mode=0o600, sync_parent=True)

    async def _wait_for_witness(self, native_key: str) -> bool:
        deadline = asyncio.timeout(self.admission_wait_s)
        try:
            async with deadline:
                while not await self.witnessed(native_key):
                    await asyncio.sleep(_ADMISSION_POLL_S)
        except TimeoutError:
            if not deadline.expired():
                raise
            return False
        return True

    async def _settle(self, slot: SendSlot, *, wait_for_witness: bool = False) -> None:
        if slot.binding_id != self._binding() or slot.cascade_id != self._cascade():
            raise AdmissionUncertainError("The send slot belongs to a previous client binding")
        if slot.phase == "submitting":
            try:
                witness = self._wait_for_witness if wait_for_witness else self.witnessed
                witnessed = await witness(slot.native_key)
            except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
                raise AdmissionUncertainError(
                    f"App admission evidence unavailable for inbox ID {slot.inbox_id}"
                ) from error
            if not witnessed:
                raise AdmissionUncertainError(
                    f"App admission is unconfirmed for inbox ID {slot.inbox_id}"
                )
            slot = slot.model_copy(update={"phase": "accepted"})
            self._save(slot)
        await self.mcp.ack_client_inbox(slot.inbox_id, native_key=slot.native_key)
        self._clear_slot()

    def _clear_slot(self) -> None:
        self.slot_path.unlink()
        fsync_parent(self.slot_path)

    async def _submit(self, item: _InboxItem) -> None:
        # Delimited, local app identity and durable operation distinguish an A-to-B-to-A binding.
        key = sha256(
            "\0".join(("antigravity", self._cascade(), self._binding(), item.operation_id)).encode()
        ).hexdigest()[:32]
        slot = SendSlot(
            binding_id=self._binding(),
            inbox_id=item.id,
            native_key=key,
            cascade_id=self._cascade(),
            phase="submitting",
        )
        self._save(slot)
        try:
            _ = await self.send(item.content, key)
        except AgyPreSubmitError:
            self._clear_slot()
            raise
        except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
            # A response error can follow an app write. Reconciliation uses only native evidence.
            try:
                await self._settle(slot)
            except AdmissionUncertainError as uncertain:
                raise uncertain from error
        else:
            await self._settle(slot, wait_for_witness=True)

    async def sweep(self) -> None:
        if self.slot_path.exists():
            slot = SendSlot.model_validate_json(self.slot_path.read_bytes())
            await self._settle(slot)
        after = 0
        while True:
            page = await self.mcp.get_inbox(after_id=after, limit=_PAGE_SIZE)
            for raw in page:
                item = _InboxItem.model_validate(raw)
                if item.id <= after:
                    raise ValueError("Client inbox page is out of order")
                await self._submit(item)
                after = item.id
            if len(page) < _PAGE_SIZE:
                return

    async def _watch(self, agent: str) -> AsyncGenerator[None]:
        async with aclosing(self.mcp.iter_sse_events(agent)) as events:
            async for event in events:
                if event.event == "keepalive" or event.data.get("event_type") == "inbox_hint":
                    yield None

    async def _report_status(self, read_status: ReadStatus) -> None:
        while True:
            status = await read_status()
            try:
                await self.mcp.report_runtime_state(status)
            except (McpRpcError, OSError, httpx.HTTPError) as error:
                # A failed report expires at the home. Inbox delivery remains independent.
                _log.debug("Attached status report failed (%s)", type(error).__name__)
            await asyncio.sleep(2)

    async def _serve_inbox(self, agent: str) -> None:
        while True:
            try:
                await self.sweep()
                async with aclosing(self._watch(agent)) as hints:
                    async for _ in hints:
                        await self.sweep()
            except (AgyPreSubmitError, httpx.TransportError, TimeoutError):
                # The slot survives lost ACKs and possible app writes.
                await asyncio.sleep(1)
            else:
                await asyncio.sleep(1)

    async def run(self, *, read_status: ReadStatus) -> None:
        agent = self.mcp.agent_uuid
        if not agent:
            raise ValueError("The attached sender requires an ordinary Agent UUID")
        self.slot_path.parent.mkdir(parents=True, exist_ok=True)
        with _exclusive(self.lock_path):
            async with asyncio.TaskGroup() as tasks:
                _ = tasks.create_task(self._report_status(read_status))
                await self._serve_inbox(agent)
