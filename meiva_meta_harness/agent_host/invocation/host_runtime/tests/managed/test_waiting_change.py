"""A change of what an Agent runs on, asked for while its turn runs."""

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import OperationalError
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from meiva.support.host_sdk import RestartSelf
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import fixture_host
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.runtime_fixture import (
    claude_agent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    ScriptedDriver,
    ScriptedSession,
    inbound_request,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT


@dataclass
class _Agent:
    """A Claude Code Agent; `running` says whether it is in a turn."""

    harnesses: RuntimeHarnesses
    writes: HostLocalWrites
    running: bool = True
    refused: str | None = None
    roster: dict[UUID, Harness] = field(default_factory=lambda: {AGENT: Harness.CLAUDE_CODE})

    def __post_init__(self) -> None:
        self.harnesses.store.running = lambda _agent: self.running
        self.harnesses.check_model = self._check

    async def _check(
        self, _harness: Harness, model: str | None, effort: str | None
    ) -> tuple[str, str | None]:
        if model is None or model == self.refused:
            raise ValueError(f"model {model} is not offered")
        return model, effort

    async def configure(self, override: dict[str, str] | None, message: str | None = None) -> int:
        request = {"agent": str(AGENT), "override": override, "message": message}
        status, _, _ = await self.harnesses.route(json.dumps(request).encode(), self.roster)
        return status

    async def end_turn(self) -> bool:
        self.running = False
        return await self.harnesses.admit(AGENT, self.roster)

    def waiting(self) -> tuple[Harness, str | None, str | None] | None:
        shown = self.harnesses.waiting.get(AGENT)
        return None if shown is None else (shown.harness, shown.model, shown.reasoning_effort)

    def runs_on(self) -> tuple[Harness, str | None]:
        model = self.harnesses.models.get(AGENT)
        return self.roster[AGENT], None if model is None else model.model

    def letter(self) -> str:
        pin = self.harnesses.store.pin(AGENT)
        assert pin is not None and pin.transition is not None
        assert pin.transition.inbox_id is not None
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            fact = read_inbound_fact(conn, AGENT, pin.transition.inbox_id)
        assert fact is not None and fact.payload_json is not None
        return fact.payload_json


def _agent(tmp_path: Path) -> _Agent:
    writes = fixture_host(tmp_path)
    return _Agent(claude_agent(tmp_path, writes), writes)


def _to_codex() -> RestartSelf:
    return RestartSelf.model_validate(
        {
            "message": "Continue with the task",
            "config_overlay": {"harness": Harness.CODEX, "llm_model": "first"},
        }
    )


async def test_the_last_change_of_a_turn_is_the_one_that_applies(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    assert await agent.configure({"model": "first"}) == 200
    assert await agent.configure({"model": "second", "reasoning_effort": "low"}) == 200

    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)
    assert agent.waiting() == (Harness.CLAUDE_CODE, "second", "low")
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "second")
    assert agent.waiting() is None


async def test_a_refused_change_leaves_the_one_that_waits(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    assert await agent.configure({"model": "first"}) == 200
    agent.refused = "typo"
    assert await agent.configure({"model": "typo"}) == 400
    assert await agent.configure({"model": "second"}, message="no switch, no letter") == 400

    assert agent.waiting() == (Harness.CLAUDE_CODE, "first", None)


async def test_a_waiting_change_survives_a_host_restart(tmp_path: Path) -> None:
    before = _agent(tmp_path)
    assert await before.configure({"harness": "codex", "model": "first"}, message="Read on") == 200

    after = _Agent(claude_agent(tmp_path, before.writes), before.writes)
    assert after.waiting() == (Harness.CODEX, "first", None)
    assert await after.end_turn()
    assert after.runs_on() == (Harness.CODEX, "first")
    assert "Read on" in after.letter()


async def test_new_settings_for_a_waiting_switch_keep_its_letter(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    await agent.harnesses.restart(AGENT, _to_codex())
    assert agent.harnesses.hands_over(AGENT)
    assert await agent.configure({"model": "second"}) == 200

    assert agent.waiting() == (Harness.CODEX, "second", None)
    assert agent.harnesses.hands_over(AGENT)
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CODEX, "second")
    assert "Continue with the task" in agent.letter()


async def test_a_change_back_to_the_running_harness_drops_the_switch(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    await agent.harnesses.restart(AGENT, _to_codex())
    assert await agent.configure({"harness": "claude_code", "model": "second"}) == 200

    assert not agent.harnesses.hands_over(AGENT)
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "second")
    pin = agent.harnesses.store.pin(AGENT)
    assert pin is not None and pin.transition is None


async def test_clearing_during_a_turn_goes_back_to_the_birth_settings(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    agent.running = False
    assert await agent.configure({"harness": "codex", "model": "first"}) == 200
    agent.running = True
    assert await agent.configure(None) == 200

    assert agent.runs_on() == (Harness.CODEX, "first")
    assert agent.waiting() == (Harness.CLAUDE_CODE, None, None)
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)


async def test_a_switch_that_became_impossible_is_shown_and_the_agent_works_on(
    tmp_path: Path,
) -> None:
    agent = _agent(tmp_path)
    assert await agent.configure({"harness": "codex", "model": "first"}) == 200
    agent.refused = "first"

    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)
    shown = agent.harnesses.waiting[AGENT]
    assert (shown.harness, shown.problem) == (Harness.CODEX, "model first is not offered")

    agent.refused = None
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CODEX, "first")
    assert agent.waiting() is None


async def test_a_change_that_could_not_be_stored_holds_the_next_turn(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    assert await agent.configure({"model": "first"}) == 200

    async def cannot_close(_agent: UUID) -> None:
        raise OperationalError("disk I/O error")

    agent.harnesses.retire_session = cannot_close
    assert not await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)
    assert agent.harnesses.waiting[AGENT].problem == "disk I/O error"

    agent.harnesses.retire_session = None
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "first")


async def test_a_message_reaches_the_running_turn_unless_the_agent_hands_over(
    tmp_path: Path,
) -> None:
    writes, session = fixture_host(tmp_path), ScriptedSession()
    handing_over, asked, shown = True, asyncio.Event(), asyncio.Event()

    def hands_over(_agent: UUID) -> bool:
        asked.set()
        return handing_over

    delivery = DeliveryService(
        writes,
        system_clock(),
        ScriptedDriver(session),
        mint_selection=lambda: "turn",
        timeline_changed=lambda _agent: shown.set(),
        hands_over=hands_over,
    )
    stop = asyncio.Event()
    _ = writes.accept(inbound_request("Root", InboxDelivery.QUEUE))
    lane = asyncio.create_task(delivery.run_inbox(AGENT, asyncio.Event(), stop))
    try:
        async with asyncio.timeout(5):
            _ = await shown.wait()
            _ = writes.accept(inbound_request("More", InboxDelivery.STEER))
            delivery.wake_all()
            _ = await asked.wait()
            assert not session.writing.is_set()
            handing_over = False
            delivery.wake_all()
            _ = await session.writing.wait()
    finally:
        session.release_write.set()
        stop.set()
        await asyncio.wait_for(lane, 5)
