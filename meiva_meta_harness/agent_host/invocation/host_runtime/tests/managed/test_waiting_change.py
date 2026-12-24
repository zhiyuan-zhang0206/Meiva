"""A change of what an Agent runs on, asked for while its turn runs."""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from sqlite3 import OperationalError
from threading import Lock
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from meiva.support.host_sdk import RestartSelf
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    PendingRuntime,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    CatalogueUnreadError,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import fixture_host
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.runtime_fixture import (
    RuntimeAgent,
    claude_agent,
    on_claude,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    ScriptedDriver,
    ScriptedSession,
    inbound_request,
)
from meiva_meta_harness.domain.inbox.host_write import AgentMovingError
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB


def _to_codex() -> RestartSelf:
    return RestartSelf.model_validate(
        {
            "message": "Continue with the task",
            "config_overlay": {"harness": Harness.CODEX, "llm_model": "first"},
        }
    )


async def test_the_last_change_of_a_turn_is_the_one_that_applies(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
    assert await agent.configure({"model": "first"}) == 200
    assert await agent.configure({"model": "second", "reasoning_effort": "low"}) == 200

    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)
    assert agent.waiting() == (Harness.CLAUDE_CODE, "second", "low")
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "second")
    assert agent.waiting() is None


async def test_a_refused_change_leaves_the_one_that_waits(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
    assert await agent.configure({"model": "first"}) == 200
    agent.refused = "typo"
    assert await agent.configure({"model": "typo"}) == 400
    assert await agent.configure({"model": "second"}, message="no switch, no letter") == 400

    assert agent.waiting() == (Harness.CLAUDE_CODE, "first", None)


async def test_a_change_no_one_can_read_is_told_and_stops_neither_host_nor_agent(
    tmp_path: Path,
) -> None:
    before = on_claude(tmp_path)
    assert await before.configure({"model": "first"}) == 200
    database = before.harnesses.store.database
    with RUNTIME_OVERRIDES_DB.write(database, darwin=False, timeout_s=5) as conn:
        _ = conn.execute("""UPDATE host_runtime_changes SET change = '{"of": "a later release"}'""")

    after = before.next_boot()
    assert after.waiting() is None
    assert await after.end_turn()
    ((told, wakes),) = after.notices()
    assert "What was saved cannot be read" in told and not wakes
    after.running = True
    assert await after.configure({"model": "second"}) == 200
    assert after.waiting() == (Harness.CLAUDE_CODE, "second", None)


async def test_new_settings_for_a_waiting_switch_keep_its_letter(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
    await agent.harnesses.restart(AGENT, _to_codex())
    assert agent.harnesses.hands_over(AGENT)
    assert await agent.configure({"model": "second"}) == 200

    assert agent.waiting() == (Harness.CODEX, "second", None)
    assert agent.harnesses.hands_over(AGENT)
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CODEX, "second")
    assert "Continue with the task" in agent.letter()


async def test_a_change_back_to_the_running_harness_drops_the_switch(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
    await agent.harnesses.restart(AGENT, _to_codex())
    assert await agent.configure({"harness": "claude_code", "model": "second"}) == 200

    assert not agent.harnesses.hands_over(AGENT)
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "second")
    pin = agent.harnesses.store.pin(AGENT)
    assert pin is not None and pin.transition is None


async def test_clearing_during_a_turn_goes_back_to_the_birth_settings(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
    agent.running = False
    assert await agent.configure({"harness": "codex", "model": "first"}) == 200
    agent.running = True
    assert await agent.configure(None) == 200

    assert agent.runs_on() == (Harness.CODEX, "first")
    assert agent.waiting() == (Harness.CLAUDE_CODE, None, None)
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)


async def test_a_catalogue_that_cannot_be_read_does_not_take_back_a_checked_switch(
    tmp_path: Path,
) -> None:
    agent = on_claude(tmp_path)
    assert await agent.configure({"harness": "codex", "model": "first"}) == 200

    async def unread(_harness: Harness, _model: str, _effort: str | None) -> tuple[str, str | None]:
        raise CatalogueUnreadError("codex did not answer in time")

    agent.harnesses.check_model = unread
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CODEX, "first")
    assert agent.notices() == []


@pytest.mark.parametrize(
    ("model", "status", "runs"), [("gpt-new", 400, "opus"), ("opus-new", 200, "opus-new")]
)
async def test_a_model_is_checked_for_the_harness_it_will_run_on(
    tmp_path: Path, model: str, status: int, runs: str
) -> None:
    agent = on_claude(tmp_path)
    agent.offers = {Harness.CODEX: {"gpt", "gpt-new"}, Harness.CLAUDE_CODE: {"opus", "opus-new"}}
    assert await agent.configure({"harness": "codex", "model": "gpt"}) == 200

    agent.checking.clear()
    agent.answer.clear()
    for_codex = asyncio.create_task(agent.configure({"model": model}))
    _ = await agent.checking.wait()
    # Meanwhile the user goes back to Claude Code.
    slow, agent.harnesses.check_model = agent.harnesses.check_model, _offers_at_once
    assert await agent.configure({"harness": "claude_code", "model": "opus"}) == 200
    agent.harnesses.check_model = slow
    agent.answer.set()

    # Whatever Codex offers, the answer is the one for Claude Code.
    assert await for_codex == status
    assert agent.waiting() == (Harness.CLAUDE_CODE, runs, None)


async def _offers_at_once(
    _harness: Harness, model: str, effort: str | None
) -> tuple[str, str | None]:
    return model, effort


async def test_a_change_that_could_not_be_stored_holds_the_next_turn(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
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


class _SlowToOpen(ScriptedDriver):
    """Its first session opens when `go_on` is set. Says what the Agent ran on at each turn."""

    def __init__(self, agent: RuntimeAgent) -> None:
        super().__init__(ScriptedSession())
        self.agent = agent
        self.opening, self.go_on, self.delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.ran_on: list[tuple[Harness, str | None]] = []

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        self.opening.set()
        _ = await self.go_on.wait()
        self.session = _ReportingSession(self)
        return self.session


class _ReportingSession(ScriptedSession):
    def __init__(self, driver: _SlowToOpen) -> None:
        super().__init__()
        self.driver = driver

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self.driver.ran_on.append(self.driver.agent.runs_on())
        self.driver.delivered.set()
        await super().deliver(inputs)


async def test_a_change_saved_while_the_next_turn_is_prepared_goes_first(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
    driver = _SlowToOpen(agent)
    _ = agent.writes.accept(inbound_request("Next", InboxDelivery.QUEUE))
    async with agent.lane(driver):
        # The lane was admitted, and no change waited then.
        _ = await driver.opening.wait()
        assert await agent.configure({"model": "first"}) == 200
        agent.running = False
        driver.go_on.set()
        _ = await driver.delivered.wait()
        assert driver.ran_on == [(Harness.CLAUDE_CODE, "first")]


async def test_a_refused_self_restart_lets_messages_reach_the_turn_again(tmp_path: Path) -> None:
    agent = on_claude(tmp_path)
    await agent.harnesses.restart(AGENT, _to_codex())
    agent.refused, agent.running = "first", False
    driver = _SlowToOpen(agent)
    driver.go_on.set()
    async with agent.lane(driver) as delivery:
        # What it is told opens its turn: nothing else would.
        _ = await driver.delivered.wait()
        assert driver.ran_on == [(Harness.CLAUDE_CODE, None)]
        _ = agent.writes.accept(inbound_request("More", InboxDelivery.STEER))
        delivery.wake_all()
        _ = await driver.session.writing.wait()


@dataclass
class _GateAMoveTakesFirst:
    """The Host's `commit_gate`. Whoever asks for it next gets it after a move stopped the Agent."""

    moves: Callable[[], None] | None = None
    lock: Lock = field(default_factory=Lock)

    def __enter__(self) -> None:
        if self.moves is not None:
            moves, self.moves = self.moves, None
            moves()
        _ = self.lock.acquire()

    def __exit__(self, *_error: object) -> None:
        self.lock.release()


def test_a_change_is_not_saved_once_a_move_has_stopped_the_agent(tmp_path: Path) -> None:
    writes, gate = fixture_host(tmp_path), _GateAMoveTakesFirst()
    writes = replace(writes, node=replace(writes.node, commit_gate=gate))
    agent = RuntimeAgent(partial(claude_agent, tmp_path, writes), writes)
    store = agent.harnesses.store
    gate.moves = partial(writes.pause, AGENT)
    with pytest.raises(AgentMovingError):
        store.queue(AGENT, PendingRuntime(revision="late", target=None))
    assert store.open_change(AGENT) is None and agent.next_boot().waiting() is None
