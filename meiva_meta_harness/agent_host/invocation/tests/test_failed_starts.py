"""A message the Host cannot hand to a harness has four tries, then a note, and waits."""

from __future__ import annotations

import asyncio
import sys
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from PIL import Image

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import (
    GapSession,
    OrderDriver,
    accept,
    accept_with_files,
    delivery_writes,
    wait_for,
    wait_turn,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGY_CLI = Path(__file__).parents[1] / "provider" / "tests" / "host_agy_cli.py"


def _cli(root: Path, text: str) -> Path:
    executable = root / "cli"
    _ = executable.write_text(text, encoding="utf-8")
    executable.chmod(0o700)
    return executable


def _working_agy() -> str:
    return f"#!{sys.executable}\n{_AGY_CLI.read_text(encoding='utf-8')}"


def _service(
    writes: HostLocalWrites, root: Path, harness: Harness, executable: Path
) -> DeliveryService:
    config = HostHarnessConfig(
        harness,
        root,
        {"HOME": str(root)},
        executable,
        root,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    driver = external_driver(writes, clock, adapter, config)
    return DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CODEX, Harness.CLAUDE_CODE])
async def test_a_harness_that_cannot_start_says_so_and_keeps_the_messages(
    tmp_path: Path, harness: Harness
) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    executable = _cli(root, f"#!/bin/sh\necho launch >> {root}/dead-launches\nexit 3\n")
    delivery = _service(writes, root, harness, executable)
    db = writes.node.agent_state_dir / str(AGENT) / "agent.db"

    def notes() -> list[object]:
        with AGENT_DB.read(db, timeout_s=2) as conn:
            items = TimelineStoreV4().read_page(conn).items
        return [item.payload for item in items if item.source == "status:failed"]

    first = accept(writes, "first", InboxDelivery.QUEUE)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        # The queue sweep of a Host wakes the lane like this, without end.
        for _ in range(100):
            wake.set()
            await asyncio.sleep(0.02)
        await wait_for(lambda: bool(notes()), "no note")
        for _ in range(20):
            wake.set()
            await asyncio.sleep(0.02)
        [note] = notes()
        assert f"({harness.value}) could not start (exit code 3)" in str(note)
        assert (root / "dead-launches").read_text(encoding="utf-8") == "launch\n" * 4
        with AGENT_DB.read(db, timeout_s=2) as conn:
            assert read_projected_turn_for_inbox(conn, first) is None
        if harness is Harness.ANTIGRAVITY:
            _ = _cli(root, _working_agy())
            second = accept(writes, "second", InboxDelivery.QUEUE)
            turns = [await wait_turn(writes, inbox_id) for inbox_id in (first, second)]
            assert turns[0].turn_key == turns[1].turn_key
            assert turns[0].status is ProjectedTurnStatus.COMPLETED
            assert notes() == [note]
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, 5)


async def test_a_message_the_host_cannot_prepare_has_four_tries_and_then_waits(
    tmp_path: Path,
) -> None:
    wake = asyncio.Event()
    writes = delivery_writes(tmp_path.resolve(), wake)

    class _BrokenHost(OrderDriver):
        broken = True
        tries = 0

        async def prepare_input(
            self, agent: UUID, session: HarnessSession, batch: HarnessTurn
        ) -> HarnessInput:
            self.tries += 1
            if self.broken:
                raise LookupError("No time zone found with key UTC")
            return await super().prepare_input(agent, session, batch)

    driver = _BrokenHost(GapSession())
    delivery = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    db = writes.node.agent_state_dir / str(AGENT) / "agent.db"

    async def sweep() -> list[str]:
        for _ in range(40):
            wake.set()
            await asyncio.sleep(0.02)
        with AGENT_DB.read(db, timeout_s=2) as conn:
            items = TimelineStoreV4().read_page(conn).items
        return [str(item.payload) for item in items if item.source == "status:failed"]

    _ = accept(writes, "first", InboxDelivery.QUEUE)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        [note] = await sweep()
        assert "(LookupError: No time zone found with key UTC). It tried 4 times" in note
        assert driver.tries == 4
        # A newer message starts new tries.
        _ = accept(writes, "second", InboxDelivery.QUEUE)
        assert len(await sweep()) == 2
        assert driver.tries == 8
        driver.broken = False
        _ = accept(writes, "third", InboxDelivery.QUEUE)
        assert len(await sweep()) == 2
        assert driver.tries == 9
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, 5)


async def test_a_broken_image_does_not_hold_up_the_messages_after_it(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    delivery = _service(writes, root, Harness.ANTIGRAVITY, _cli(root, _working_agy()))
    broken = BytesIO()
    Image.new("RGB", (2, 2)).save(broken, "PNG", exif=b"Exif\0\0not a TIFF header")
    image = accept_with_files(writes, {"photo.png": broken.getvalue()})
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        turn = await wait_turn(writes, image, status=ProjectedTurnStatus.COMPLETED)
        text = accept(writes, "after the image", InboxDelivery.QUEUE)
        later = await wait_turn(writes, text, status=ProjectedTurnStatus.COMPLETED)
        assert later.turn_key != turn.turn_key
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, 5)
