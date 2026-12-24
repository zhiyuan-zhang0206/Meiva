"""A change of what an Agent runs on, asked for while its turn runs."""

import asyncio
import json
from collections.abc import AsyncGenerator, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from sqlite3 import OperationalError
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from meiva.support.host_sdk import RestartSelf
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    StoredRuntimePin,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    CatalogueUnreadError,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import (
    MeivaHarnessConfigs,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import fixture_host
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.runtime_fixture import (
    claude_agent,
    meiva_agent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    ScriptedDriver,
    ScriptedSession,
    inbound_request,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.meiva_config_fixture import (
    meiva_config,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.runtime_changes import RUNTIME_CHANGES_DB
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB


@dataclass
class _Agent:
    """A Claude Code Agent; `running` says whether it is in a turn."""

    harnesses: RuntimeHarnesses
    writes: HostLocalWrites
    running: bool = True
    refused: str | None = None
    offers: dict[Harness, set[str]] | None = None
    checking: asyncio.Event = field(default_factory=asyncio.Event)
    answer: asyncio.Event = field(default_factory=asyncio.Event)
    roster: dict[UUID, Harness] = field(default_factory=lambda: {AGENT: Harness.CLAUDE_CODE})

    def __post_init__(self) -> None:
        self.harnesses.store.running = lambda _agent: self.running
        self.harnesses.check_model = self._check
        self.answer.set()

    async def _check(
        self, harness: Harness, model: str | None, effort: str | None
    ) -> tuple[str, str | None]:
        self.checking.set()
        _ = await self.answer.wait()
        offered = self.offers is None or model in self.offers[harness]
        if model is None or model == self.refused or not offered:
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

    def notices(self) -> list[tuple[str, bool]]:
        """What the Agent was told, and whether it opens a turn."""
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            rows = conn.execute(
                "SELECT content, payload_json FROM host_inbox WHERE kind = 'system_notice'"
            ).fetchall()
        return [(str(content), payload is None) for content, payload in rows]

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


def _next_boot(before: _Agent, tmp_path: Path) -> _Agent:
    """The Agent as its Host finds it when it starts again."""
    return _Agent(claude_agent(tmp_path, before.writes), before.writes)


def _pins(agent: _Agent) -> list[tuple[str | None, int]]:
    """What a Host on a release without waiting changes reads."""
    database = agent.harnesses.store.database
    with RUNTIME_OVERRIDES_DB.read(database, timeout_s=5) as conn:
        cursor = conn.execute("SELECT pin, switched FROM host_runtime_overrides")
        return TypeAdapter(list[tuple[str | None, int]]).validate_python(cursor.fetchall())


def _write_pin(agent: _Agent, pin: str) -> None:
    """Store `pin` as such a Host does."""
    database = agent.harnesses.store.database
    with RUNTIME_OVERRIDES_DB.write(database, darwin=False, timeout_s=5) as conn:
        _ = conn.execute(
            "INSERT OR REPLACE INTO host_runtime_overrides (agent, pin, switched) VALUES (?, ?, 0)",
            (str(AGENT), pin),
        )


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

    after = _next_boot(before, tmp_path)
    assert after.waiting() == (Harness.CODEX, "first", None)
    assert await after.end_turn()
    assert after.runs_on() == (Harness.CODEX, "first")
    assert "Read on" in after.letter()


async def test_a_host_on_the_release_before_reads_only_the_present_settings(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    assert await agent.configure({"model": "first"}) == 200
    assert _pins(agent) == []

    assert await agent.end_turn()
    present = _pins(agent)
    agent.running = True
    assert await agent.configure({"harness": "codex", "model": "second"}, message="Read on") == 200
    await agent.harnesses.restart(AGENT, _to_codex())
    assert _pins(agent) == present


async def test_a_change_from_before_a_later_configure_is_given_up(tmp_path: Path) -> None:
    before = _agent(tmp_path)
    assert await before.configure({"model": "first"}) == 200
    # The Host went back a release, and the Agent was configured there.
    later = StoredRuntimePin(harness=Harness.CLAUDE_CODE, model="later")
    _write_pin(before, later.model_dump_json())

    after = _next_boot(before, tmp_path)
    assert await after.end_turn()
    assert after.waiting() is None
    assert after.harnesses.store.pin(AGENT) == later
    ((told, wakes),) = after.notices()
    assert "configured again" in told and not wakes
    assert _next_boot(before, tmp_path).waiting() is None


async def test_a_change_no_one_can_read_stops_neither_host_nor_agent(tmp_path: Path) -> None:
    before = _agent(tmp_path)
    assert await before.configure({"model": "first"}) == 200
    changes = before.harnesses.store.changes
    with RUNTIME_CHANGES_DB.write(changes, darwin=False, timeout_s=5) as conn:
        _ = conn.execute("""UPDATE host_runtime_changes SET change = '{"of": "a later release"}'""")

    after = _next_boot(before, tmp_path)
    assert after.waiting() is None
    assert await after.end_turn()
    after.running = True
    assert await after.configure({"model": "second"}) == 200
    assert after.waiting() == (Harness.CLAUDE_CODE, "second", None)


async def test_a_self_restart_that_waited_on_the_release_before_is_carried_out(
    tmp_path: Path,
) -> None:
    before = _agent(tmp_path)
    _write_pin(
        before,
        """{"pin": null, "restart": {
            "target": {"harness": "codex", "model": "first", "reasoning_effort": null},
            "transition": {"from_harness": "claude_code", "to_harness": "codex",
                "reason": "the Agent requested a switch at turn end",
                "decided_at": "2026-12-24T00:00:00Z", "wake": true}}}""",
    )

    after = _next_boot(before, tmp_path)
    assert after.waiting() == (Harness.CODEX, "first", None)
    assert _pins(after) == []
    again = _next_boot(before, tmp_path)
    assert await again.end_turn()
    assert again.runs_on() == (Harness.CODEX, "first")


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


@pytest.mark.parametrize("own_restart", [False, True])
async def test_a_switch_that_is_refused_at_the_end_is_over_and_the_agent_is_told(
    tmp_path: Path, own_restart: bool
) -> None:
    agent = _agent(tmp_path)
    if own_restart:
        await agent.harnesses.restart(AGENT, _to_codex())
    else:
        assert await agent.configure({"harness": "codex", "model": "first"}) == 200
    agent.refused = "first"

    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)
    assert agent.waiting() is None and not agent.harnesses.hands_over(AGENT)
    ((told, wakes),) = agent.notices()
    assert "model first is not offered" in told
    # Only an Agent that had stopped working for its successor is woken.
    assert wakes is own_restart


async def test_a_catalogue_that_cannot_be_read_does_not_take_back_a_checked_switch(
    tmp_path: Path,
) -> None:
    agent = _agent(tmp_path)
    assert await agent.configure({"harness": "codex", "model": "first"}) == 200

    async def unread(_harness: Harness, _model: str, _effort: str | None) -> tuple[str, str | None]:
        raise CatalogueUnreadError("codex did not answer in time")

    agent.harnesses.check_model = unread
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CODEX, "first")
    assert agent.notices() == []


async def test_a_model_is_checked_for_the_harness_it_will_run_on(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    agent.offers = {Harness.CODEX: {"gpt", "gpt-new"}, Harness.CLAUDE_CODE: {"opus"}}
    assert await agent.configure({"harness": "codex", "model": "gpt"}) == 200

    agent.checking.clear()
    agent.answer.clear()
    for_codex = asyncio.create_task(agent.configure({"model": "gpt-new"}))
    _ = await agent.checking.wait()
    # Meanwhile the user goes back to Claude Code.
    slow, agent.harnesses.check_model = agent.harnesses.check_model, _offers_at_once
    assert await agent.configure({"harness": "claude_code", "model": "opus"}) == 200
    agent.harnesses.check_model = slow
    agent.answer.set()

    assert await for_codex == 400
    assert agent.waiting() == (Harness.CLAUDE_CODE, "opus", None)


async def _offers_at_once(
    _harness: Harness, model: str, effort: str | None
) -> tuple[str, str | None]:
    return model, effort


async def test_a_new_letter_after_a_failed_switch_is_the_one_delivered(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    switch = {"harness": "codex", "model": "first"}
    assert await agent.configure(switch, message="The old letter") == 200
    with _read_only(agent.harnesses.store.database):
        assert not await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)

    agent.running = True
    assert await agent.configure(switch, message="The new letter") == 200
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CODEX, "first")
    assert "The new letter" in agent.letter() and "The old letter" not in agent.letter()


@pytest.mark.parametrize("during_a_turn", [False, True])
async def test_the_built_in_harness_launches_only_on_settings_that_are_stored(
    tmp_path: Path, during_a_turn: bool
) -> None:
    writes, launched = fixture_host(tmp_path), meiva_config(tmp_path, tmp_path)

    def build(entry: AgentConfig) -> MeivaHarnessConfig:
        return replace(launched, model=entry.model or "")

    launches = MeivaHarnessConfigs(build, {AGENT: replace(launched, model="born")})
    agent = _Agent(meiva_agent(tmp_path, writes, launches), writes, running=during_a_turn)
    agent.roster[AGENT] = Harness.MEIVA
    if during_a_turn:
        assert await agent.configure({"model": "new"}) == 200
    with _read_only(agent.harnesses.store.database):
        if during_a_turn:
            assert not await agent.end_turn()
        else:
            with pytest.raises(OperationalError):
                _ = await agent.configure({"model": "new"})
    assert launches.configs[AGENT].model == "born"

    if not during_a_turn:
        assert await agent.configure({"model": "new"}) == 200
    assert await agent.end_turn()
    assert launches.configs[AGENT].model == "new"


@contextmanager
def _read_only(database: Path) -> Generator[None]:
    database.chmod(0o400)
    try:
        yield
    finally:
        # SQLite gave the files it made meanwhile the same mode.
        for path in database.parent.glob(f"{database.name}*"):
            path.chmod(0o600)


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


@asynccontextmanager
async def _lane(agent: _Agent, driver: ScriptedDriver) -> AsyncGenerator[DeliveryService]:
    """The lane of an Agent that is between two turns, put together as the Host does."""
    harnesses, stop = agent.harnesses, asyncio.Event()

    async def admit(_agent: UUID) -> bool:
        return await harnesses.admit(AGENT, agent.roster)

    delivery = DeliveryService(
        agent.writes,
        system_clock(),
        driver,
        mint_selection=lambda: "turn",
        admit=admit,
        pending_change=lambda _agent: harnesses.store.pending(AGENT) is not None,
        hands_over=harnesses.hands_over,
        agent_lock=lambda _agent: harnesses.locks.setdefault(AGENT, asyncio.Lock()),
    )
    harnesses.retire_session = delivery.quiesce
    harnesses.notify = lambda _agent: delivery.wake_all()
    lane = asyncio.create_task(delivery.run_inbox(AGENT, asyncio.Event(), stop))
    try:
        async with asyncio.timeout(10):
            yield delivery
    finally:
        driver.session.release_write.set()
        stop.set()
        await asyncio.wait_for(lane, 5)


class _SlowToOpen(ScriptedDriver):
    """Its first session opens when `go_on` is set. Says what the Agent ran on at each turn."""

    def __init__(self, agent: _Agent) -> None:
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
    agent = _agent(tmp_path)
    driver = _SlowToOpen(agent)
    _ = agent.writes.accept(inbound_request("Next", InboxDelivery.QUEUE))
    async with _lane(agent, driver):
        # The lane was admitted, and no change waited then.
        _ = await driver.opening.wait()
        assert await agent.configure({"model": "first"}) == 200
        agent.running = False
        driver.go_on.set()
        _ = await driver.delivered.wait()
        assert driver.ran_on == [(Harness.CLAUDE_CODE, "first")]


async def test_a_refused_self_restart_lets_messages_reach_the_turn_again(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    await agent.harnesses.restart(AGENT, _to_codex())
    agent.refused, agent.running = "first", False
    driver = _SlowToOpen(agent)
    driver.go_on.set()
    async with _lane(agent, driver) as delivery:
        # What it is told opens its turn: nothing else would.
        _ = await driver.delivered.wait()
        assert driver.ran_on == [(Harness.CLAUDE_CODE, None)]
        _ = agent.writes.accept(inbound_request("More", InboxDelivery.STEER))
        delivery.wake_all()
        _ = await driver.session.writing.wait()
