"""Deliver claimed Meiva Inbox rows to one live Codex Desktop thread."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import aclosing, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import httpx

from base.api_contracts.external_bridge.wire import AdmissionReceipt, BridgeInboxItem
from base.lm.harness.codex.desktop import (
    DesktopAttachError,
    DesktopSession,
    DesktopSteerRejectedError,
)
from base.lm.harness.codex.frames import JsonRpcError, TransportClosedError
from base.lm.harness.delivery import HarnessInput, InputBlock, TextBlock

from .bridge_attachments import combine_prompt_and_notice, stage_bridge_attachments
from .bridge_client import BridgeClient
from .codex_driver import CodexDriver
from .codex_socket import CodexServer
from .codex_state import CodexState, NativeInput

_log = logging.getLogger(__name__)
_SWEEP_SECONDS = 3
_BLOCKED = (DesktopAttachError, TransportClosedError, JsonRpcError, OSError)


@dataclass(frozen=True, slots=True)
class CodexSender:
    bridge: BridgeClient
    state: CodexState
    servers: Callable[[], tuple[CodexServer, ...]]
    session: Callable[[Path, asyncio.Event], DesktopSession]
    clock: Callable[[], float] | None = None

    async def _flush(self) -> None:
        while events := self.state.pending(25):
            watermark = await self.bridge.events(events)
            if not events[-1].seq <= watermark <= self.state.checkpoint().seq:
                raise ValueError("Host returned a watermark outside the Codex Bridge outbox")
            self.state.release(watermark)

    async def _ack(self, item: BridgeInboxItem, native: NativeInput) -> None:
        await self.bridge.ack(item, AdmissionReceipt(provider="codex", native_key=native.key))

    async def _build_input(self, item: BridgeInboxItem, key: str) -> HarnessInput | None:
        if not item.attachments:
            return HarnessInput(key=key, blocks=(TextBlock(text=item.content),))
        try:
            prepared = await stage_bridge_attachments(
                self.bridge,
                item,
                uploads_dir=self.state.database.parent / "uploads",
            )
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.TransportError) as error:
            _log.warning(
                "Failed to stage attachments for inbox %d (%s)",
                item.inbox_id,
                type(error).__name__,
            )
            return None
        prompt_text = combine_prompt_and_notice(item.content, prepared.notice_text)
        blocks: list[InputBlock] = []
        if prompt_text.strip():
            blocks.append(TextBlock(text=prompt_text))
        blocks.extend(prepared.image_blocks())
        return HarnessInput(key=key, blocks=tuple(blocks))

    async def _submit(self, driver: CodexDriver, item: BridgeInboxItem) -> bool:
        operation = item.operation_id
        prior = self.state.native_input(operation)
        if prior is not None and not prior.rejected:
            if not prior.admitted:
                await driver.read_tail()
                prior = self.state.native_input(operation)
            if prior is None or not prior.admitted:
                return False
            await self._ack(item, prior)
            return True

        driver.set_status(busy=await driver.session.read_status() == "active")
        driver.drain()
        expected = driver.active_turn
        if driver.status == "running" and (
            not expected or (prior is not None and prior.expected == expected)
        ):
            # No turn to steer yet, or this one already refused the row. Stopping the sweep keeps
            # later rows behind it until the turn ends or changes.
            return False
        if driver.status == "idle":
            expected = None
        scope = self.bridge.binding
        key = sha256(f"{scope.binding_id}\0{scope.generation}\0{operation}".encode()).hexdigest()[
            :32
        ]
        message = await self._build_input(item, key)
        if message is None:
            return False
        native = self.state.record(operation, key, expected)
        try:
            turn = await driver.session.send(message, expected)
        except DesktopSteerRejectedError as error:
            self.state.reject(operation)
            _log.warning(
                "Inbox %d waits for the turn that refused its steer to end: %s",
                item.inbox_id,
                error,
            )
            return False
        except (JsonRpcError, ValueError, OSError, TransportClosedError) as error:
            _log.warning(
                "Inbox %d awaits exact Codex input evidence (%s)",
                item.inbox_id,
                type(error).__name__,
            )
            raise TransportClosedError(
                "Codex admission is uncertain; reconcile the history tail"
            ) from error
        with self.state.edit() as edit:
            edit.receive(native, turn)
        driver.active_turn = turn
        driver.status = "running"
        driver.drain()
        await self._ack(item, native)
        return True

    async def _sweep(self, driver: CodexDriver) -> None:
        cursor = 0
        while True:
            page = await self.bridge.pull(cursor, limit=1)
            if page.items and not driver.session.subscribed:
                if not driver.owns_thread:
                    return
                # A closed thread is loaded only here, for a message that needs it.
                await driver.subscribe()
            for item in page.items:
                if item.inbox_id <= cursor:
                    raise ValueError("Bridge Inbox page is out of order")
                if not await self._submit(driver, item):
                    return
                cursor = item.inbox_id
            if page.next_cursor is None:
                return
            if page.next_cursor != cursor:
                raise ValueError("Bridge Inbox cursor does not identify its last item")

    async def cycle(self, driver: CodexDriver) -> None:
        driver.drain()
        if driver.session.failure is not None:
            raise TransportClosedError(driver.session.failure)
        if not driver.session.subscribed and await driver.session.read_status() != "notLoaded":
            await driver.subscribe()
        driver.publish_status()
        await self._flush()
        await self._sweep(driver)
        driver.publish_status()
        await self._flush()

    async def _watch(self, wake: asyncio.Event) -> None:
        while True:
            try:
                async with aclosing(self.bridge.hints()) as hints:
                    async for _hint in hints:
                        wake.set()
            except (httpx.TransportError, httpx.HTTPStatusError):
                wake.set()
            await asyncio.sleep(_SWEEP_SECONDS)

    async def _attach(self, drivers: Sequence[CodexDriver]) -> CodexDriver:
        """The App Server that has the thread open, else the one of the thread's own client."""
        closed: list[CodexDriver] = []
        failure: Exception | None = None
        for driver in drivers:
            try:
                await driver.attach()
            except _BLOCKED as error:
                failure = failure or error
                continue
            if driver.session.subscribed:
                return driver
            closed.append(driver)
        if not closed:
            raise failure or DesktopAttachError("This machine has no Codex App Server socket")
        driver = next((driver for driver in closed if driver.owns_thread), closed[0])
        if not driver.owns_thread:
            # Its history is readable here, but no message reaches it until its client runs.
            driver.status = "unavailable"
        return driver

    async def serve(self, wake: asyncio.Event) -> str | None:
        """Follow the thread until its App Server is gone, and return what blocks delivery."""
        # The Host proves the claim before opening any provider connection.
        _ = await self.bridge.pull(0)
        servers = self.servers()
        drivers = [
            CodexDriver(
                self.session(server.path, wake),
                self.state,
                clock=self.clock,
                serves_cli=server.serves_cli,
            )
            for server in servers
        ]
        driver = drivers[0]
        try:
            driver = await self._attach(drivers)
            _log.info("Attached Codex thread via App Server PID %s", driver.session.transport.pid)
            # A closed thread may be opened next on an App Server that starts later.
            while driver.session.subscribed or self.servers() == servers:
                wake.clear()
                await self.cycle(driver)
                with suppress(TimeoutError):
                    _ = await asyncio.wait_for(wake.wait(), _SWEEP_SECONDS)
        except _BLOCKED as error:
            driver.status = "unavailable"
            driver.publish_status()
            await self._flush()
            return str(error)
        else:
            return None
        finally:
            for opened in drivers:
                await opened.session.close()

    async def run(self) -> None:
        wake = asyncio.Event()
        blocked: str | None = None
        async with asyncio.TaskGroup() as tasks:
            watch = tasks.create_task(self._watch(wake))
            try:
                while True:
                    try:
                        reason = await self.serve(wake)
                        if reason not in (None, blocked):
                            _log.warning("Codex Bridge blocked: %s", reason)
                        blocked = reason
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code not in {401, 403, 409}:
                            raise
                        _log.warning(
                            "Host refused the Codex Bridge binding: HTTP %d",
                            error.response.status_code,
                        )
                        return
                    except httpx.TransportError as error:
                        _log.debug("Bridge Host connection unavailable (%s)", type(error).__name__)
                    await asyncio.sleep(_SWEEP_SECONDS)
            finally:
                _ = watch.cancel()
