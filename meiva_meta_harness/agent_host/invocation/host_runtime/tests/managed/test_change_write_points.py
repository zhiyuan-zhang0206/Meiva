"""Every write that a change of an Agent's settings makes, each failing in turn.

A Host that ends right after a write leaves what it leaves when that write works and every later one
fails, so a row of the table with a restart is a crash. The settings, the change and why it is refused
are written together: one of their statements that fails takes the others back. The failures are
SQLite's own, in the real databases.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.db.sqlite.schema import SqliteSchema
from base.host.boundary.untyped import object_sequence
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from meiva.support.host_sdk import RestartSelf
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.runtime_fixture import (
    RuntimeAgent,
    on_claude,
    on_meiva,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    ScriptedDriver,
    ScriptedSession,
    inbound_request,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB

# What each write does to which table.
_WRITES: dict[str, tuple[SqliteSchema, str]] = {
    "ask": (RUNTIME_OVERRIDES_DB, "INSERT ON host_runtime_changes WHEN NEW.refused IS NULL"),
    "letter": (AGENT_DB, "INSERT ON host_inbox WHEN NEW.kind = 'harness_handoff'"),
    "pin": (RUNTIME_OVERRIDES_DB, "INSERT ON host_runtime_overrides"),
    "refused": (RUNTIME_OVERRIDES_DB, "INSERT ON host_runtime_changes WHEN NEW.refused NOTNULL"),
    "notice": (AGENT_DB, "INSERT ON host_inbox WHEN NEW.kind = 'system_notice'"),
    "over": (RUNTIME_OVERRIDES_DB, "DELETE ON host_runtime_changes"),
}


@contextmanager
def _failing(agent: RuntimeAgent, writes: Sequence[str]) -> Generator[None]:
    files = {
        RUNTIME_OVERRIDES_DB: agent.harnesses.store.database,
        AGENT_DB: agent.writes.agent_database(AGENT),
    }

    def each(statement: Callable[[str, str], str]) -> None:
        for name in writes:
            schema, event = _WRITES[name]
            with schema.write(files[schema], darwin=False, timeout_s=5) as conn:
                _ = conn.execute(statement(name, event))

    each(
        lambda name, event: (
            f"CREATE TRIGGER \"fail {name}\" BEFORE {event} BEGIN SELECT RAISE(ABORT, 'disk I/O error'); END"
        )
    )
    try:
        yield
    finally:
        each(lambda name, _event: f'DROP TRIGGER "fail {name}"')


class _OpeningSession(ScriptedSession):
    def __init__(self, opened: asyncio.Event) -> None:
        super().__init__()
        self._opened = opened

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        await super().deliver(inputs)
        self._opened.set()


class _Listening(ScriptedDriver):
    """Keeps the letters that a turn opens with."""

    def __init__(self) -> None:
        super().__init__(ScriptedSession())
        self.letters: list[str] = []
        self.opened = asyncio.Event()

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        self.session = _OpeningSession(self.opened)
        return self.session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        if batch.handoff is not None and batch.handoff.payload_json is not None:
            self.letters.append(batch.handoff.payload_json)
        return await super().prepare_input(agent, session, batch)


async def _letters_of_the_next_turn(agent: RuntimeAgent) -> list[str]:
    driver = _Listening()
    _ = agent.writes.accept(inbound_request("Next", InboxDelivery.QUEUE))
    async with agent.lane(driver):
        _ = await driver.opened.wait()
    return driver.letters


def _handoffs(agent: RuntimeAgent) -> int:
    with agent.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        ((count,),) = TypeAdapter(list[tuple[int]]).validate_python(
            object_sequence(
                conn.execute(
                    "SELECT count(*) FROM host_inbox WHERE kind = 'harness_handoff'"
                ).fetchall()
            )
        )
    return count


async def _user_switches(tmp_path: Path) -> RuntimeAgent:
    agent = on_claude(tmp_path)
    codex = {"harness": "codex", "model": "first"}
    assert await agent.configure(codex, message="Continue with the task") == 200
    return agent


async def _agent_switches(tmp_path: Path) -> RuntimeAgent:
    agent = on_claude(tmp_path)
    overlay = {"harness": Harness.CODEX, "llm_model": "first"}
    request = {"message": "Continue with the task", "config_overlay": overlay}
    await agent.harnesses.restart(AGENT, RestartSelf.model_validate(request))
    return agent


# What a Host on 75c93afb57 stored when an Agent asked for its own restart, written by its code.
_QUEUED = (
    '{"pin":null,"restart":{"target":{"harness":"codex","model":"first","reasoning_effort":null},'
    '"transition":{"from_harness":"claude_code","to_harness":"codex","reason":"the Agent requested a '
    'switch at turn end","decided_at":"2026-12-24T00:00:00Z","inbox_id":1,"wake":true}}}'
)
_QUEUED_LETTER = {
    "id": 1,
    "inbox_operation_id": "3772da10332a795c353a83c85611a401b09683e43b5a86631926724e4eff9ae3",
    "principal": "system",
    "operation_key": "harness-switch:64bb99e7fb1cf2fe15c43070c3023088a5e5eda79db89f043a1cc616f2d069e2",
    "digest": "f7fedc48af03a239ec29064f057293411e9f268168dac360863770ab593077ee",
    "kind": "harness_handoff",
    "content": "<system_note>\nHarness switched from claude_code to codex because the Agent requested "
    "a switch at turn end.\n</system_note>",
    "payload_json": json.dumps(
        {
            "notes": [
                {
                    "text": "<system_note>\nPredecessor letter delivered by MMHR:\n\n"
                    "Continue with the task\n</system_note>",
                    "tag": "harness_switch",
                    "picked_up_at": "2026-12-24T16:25:23.332865Z",
                    "created_at": "2026-12-24T16:25:23.332865Z",
                }
            ]
        }
    ),
    "delivery": "steer",
    "received_at": "2026-12-24T16:25:23.334+00:00",
}


# The database of that release.
_RELEASED_DB = SqliteSchema(
    version=1,
    ddl="""
CREATE TABLE host_runtime_overrides (
    agent TEXT PRIMARY KEY,
    pin TEXT,
    switched INTEGER NOT NULL CHECK (switched IN (0, 1))
) STRICT;
""",
)


def _back_a_release(agent: RuntimeAgent) -> None:
    """The statements of the runbook (Manual recovery)."""
    database = agent.harnesses.store.database
    with RUNTIME_OVERRIDES_DB.write(database, darwin=False, timeout_s=5) as conn:
        _ = conn.execute("DROP TABLE host_runtime_changes")
        _ = conn.execute("PRAGMA user_version = 1")


def _pins(agent: RuntimeAgent, schema: SqliteSchema) -> list[object]:
    with schema.read(agent.harnesses.store.database, timeout_s=5) as conn:
        return conn.execute("SELECT agent, pin, switched FROM host_runtime_overrides").fetchall()


def _released(tmp_path: Path) -> RuntimeAgent:
    """An Agent whose Host was on that release and has not started since."""
    agent = on_claude(tmp_path)
    _back_a_release(agent)
    database = agent.harnesses.store.database
    with _RELEASED_DB.write(database, darwin=False, timeout_s=5) as conn:
        _ = conn.execute(
            "INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, ?, 0)",
            (str(AGENT), _QUEUED),
        )
    names = ", ".join(_QUEUED_LETTER)
    marks = ", ".join("?" * len(_QUEUED_LETTER))
    with agent.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            f"INSERT INTO host_inbox ({names}) VALUES ({marks})",  # noqa: S608
            tuple(_QUEUED_LETTER.values()),
        )
    return agent


async def _agent_switched_before_the_update(tmp_path: Path) -> RuntimeAgent:
    return _released(tmp_path).next_boot()


async def _user_sets_a_model(tmp_path: Path) -> RuntimeAgent:
    agent = on_meiva(tmp_path)
    assert await agent.configure({"model": "first"}) == 200
    return agent


@dataclass(frozen=True)
class _Change:
    ask: Callable[[Path], Awaitable[RuntimeAgent]]
    writes: tuple[str, ...]
    before: tuple[Harness, str | None] = (Harness.CLAUDE_CODE, None)
    after: tuple[Harness, str | None] = (Harness.CODEX, "first")
    letter: bool = True


_CHANGES = {
    "user switches": _Change(_user_switches, ("letter", "pin", "over")),
    "agent switches": _Change(_agent_switches, ("letter", "pin", "over")),
    "switch from the release before": _Change(_agent_switched_before_the_update, ("pin", "over")),
    "user sets a model": _Change(
        _user_sets_a_model,
        ("pin", "over"),
        (Harness.MEIVA, "born"),
        (Harness.MEIVA, "first"),
        letter=False,
    ),
}


def _each_write(writes: Sequence[str]) -> list[int]:
    return list(range(len(writes) + 1))


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize(
    ("name", "works"),
    [(name, works) for name, change in _CHANGES.items() for works in _each_write(change.writes)],
)
async def test_a_change_is_made_once_whichever_write_fails(
    tmp_path: Path, name: str, works: int, restarts: bool
) -> None:
    change = _CHANGES[name]
    agent = await change.ask(tmp_path)
    made = works == len(change.writes)
    with _failing(agent, change.writes[works:]):
        # Until the settings are stored the next turn waits.
        assert await agent.end_turn() is made
        assert agent.runs_on() == (change.after if made else change.before)
        assert (agent.waiting() is None) is made

    agent = agent.next_boot() if restarts else agent
    assert await agent.end_turn()
    assert agent.runs_on() == change.after and agent.waiting() is None
    letters = await _letters_of_the_next_turn(agent)
    assert ["Continue with the task" in letter for letter in letters] == [True] * change.letter
    assert agent.notices() == [] and _handoffs(agent) == change.letter

    # Nothing is left over that would bring the settings back after others were set.
    assert await agent.configure({"model": "later"}) == 200
    assert await agent.end_turn()
    again = agent.next_boot()
    assert again.runs_on() == (change.after[0], "later") and again.waiting() is None


_REFUSAL = ("refused", "notice", "over")


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize(
    ("name", "works"),
    [
        (name, works)
        for name in ("user switches", "agent switches", "switch from the release before")
        for works in _each_write(_REFUSAL)
    ],
)
async def test_a_refusal_is_final_and_told_once_whichever_write_fails(
    tmp_path: Path, name: str, works: int, restarts: bool
) -> None:
    change = _CHANGES[name]
    agent = await change.ask(tmp_path)
    agent.refused, decided = "first", works > 0
    with _failing(agent, _REFUSAL[works:]):
        assert await agent.end_turn() is decided
        assert agent.runs_on() == change.before
        assert (agent.waiting() is None) is decided
        assert not (decided and agent.harnesses.hands_over(AGENT))

    agent = agent.next_boot() if restarts else agent
    # Codex offers the model again. That does not take back a refusal.
    agent.refused = None if decided else "first"
    assert await agent.end_turn()
    assert agent.runs_on() == change.before and agent.waiting() is None
    ((told, wakes),) = agent.notices()
    assert "model first is not offered" in told
    # Only an Agent that had stopped working for its successor is woken.
    assert wakes is (name != "user switches")
    assert await _letters_of_the_next_turn(agent) == []
    again = agent.next_boot()
    assert await again.end_turn()
    assert again.runs_on() == change.before and len(again.notices()) == 1


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("asked_before", [False, True])
async def test_a_request_that_cannot_be_saved_changes_nothing(
    tmp_path: Path, asked_before: bool, restarts: bool
) -> None:
    agent = on_claude(tmp_path)
    if asked_before:
        assert await agent.configure({"model": "first"}) == 200
    waiting = agent.waiting()
    with _failing(agent, ["ask"]), pytest.raises(SQLiteError):
        _ = await agent.configure({"model": "second"})
    agent = agent.next_boot() if restarts else agent
    assert agent.waiting() == waiting
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "first" if asked_before else None)


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize(
    ("asked_before", "works"),
    [(False, works) for works in range(3)] + [(True, works) for works in range(4)],
)
async def test_a_change_between_two_turns_is_made_or_answered_with_the_failure(
    tmp_path: Path, asked_before: bool, works: int, restarts: bool
) -> None:
    agent = on_claude(tmp_path)
    if asked_before:
        # The turn ended, and the lane has not made this change yet.
        assert await agent.configure({"model": "first"}) == 200
    agent.running = False
    writes = ("letter", "pin", "over") if asked_before else ("letter", "pin")
    made = works == len(writes)
    switch = {"harness": "codex", "model": "second"}
    with _failing(agent, writes[works:]):
        if made:
            assert await agent.configure(switch, message="Continue with the task") == 200
        else:
            with pytest.raises(SQLiteError):
                _ = await agent.configure(switch, message="Continue with the task")
        assert agent.runs_on() == (
            (Harness.CODEX, "second") if made else (Harness.CLAUDE_CODE, None)
        )

    agent = agent.next_boot() if restarts else agent
    assert await agent.end_turn()
    kept = (Harness.CLAUDE_CODE, "first" if asked_before else None)
    assert agent.runs_on() == ((Harness.CODEX, "second") if made else kept)
    assert agent.waiting() is None and agent.notices() == []
    assert len(await _letters_of_the_next_turn(agent)) == made


async def test_a_restart_that_waits_during_the_update_is_moved_whole_or_not_at_all(
    tmp_path: Path,
) -> None:
    before = _released(tmp_path)
    database, stored = before.harnesses.store.database, _pins(before, _RELEASED_DB)
    with _RELEASED_DB.write(database, darwin=False, timeout_s=5) as conn:
        _ = conn.execute(
            "CREATE TRIGGER fail BEFORE UPDATE ON host_runtime_overrides "
            "BEGIN SELECT RAISE(ABORT, 'disk I/O error'); END"
        )
    with pytest.raises(SQLiteError):
        _ = before.next_boot()
    assert _pins(before, _RELEASED_DB) == stored
    with _RELEASED_DB.write(database, darwin=False, timeout_s=5) as conn:
        _ = conn.execute("DROP TRIGGER fail")
        # What is wrong with one Agent does not hold up the others.
        _ = conn.execute(
            "INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, 'no pin', 0)",
            (str(OTHER_AGENT),),
        )

    agent = before.next_boot()
    assert list(agent.harnesses.store.unreadable) == [OTHER_AGENT]
    assert agent.waiting() == (Harness.CODEX, "first", None) and agent.harnesses.hands_over(AGENT)
    assert agent.runs_on() == (Harness.CLAUDE_CODE, None)
    assert await agent.end_turn()
    assert len(await _letters_of_the_next_turn(agent)) == _handoffs(agent) == 1


async def test_going_back_a_release_keeps_the_settings_and_gives_up_the_change(
    tmp_path: Path,
) -> None:
    agent = on_claude(tmp_path)
    agent.running = False
    assert await agent.configure({"model": "first"}) == 200
    agent.running = True
    assert await agent.configure({"model": "second"}) == 200
    stored = _pins(agent, RUNTIME_OVERRIDES_DB)
    _back_a_release(agent)
    assert _pins(agent, _RELEASED_DB) == stored != []

    again = agent.next_boot()
    assert again.runs_on() == (Harness.CLAUDE_CODE, "first") and again.waiting() is None


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("fails", ["pin", "over"])
async def test_going_back_to_the_present_settings_is_made_like_any_other_change(
    tmp_path: Path, fails: str, restarts: bool
) -> None:
    """What the Agent runs on does not tell whether this change was made."""
    agent = on_claude(tmp_path)
    agent.running = False
    assert await agent.configure({"model": "first"}) == 200
    agent.running = True
    assert await agent.configure({"model": "second"}) == 200
    assert await agent.configure({"model": "first"}) == 200
    with _failing(agent, [fails]):
        assert not await agent.end_turn()
        assert agent.waiting() == (Harness.CLAUDE_CODE, "first", None)

    agent = agent.next_boot() if restarts else agent
    assert agent.waiting() == (Harness.CLAUDE_CODE, "first", None)
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "first") and agent.waiting() is None


@pytest.mark.parametrize("in_a_turn", [False, True])
@pytest.mark.parametrize("fails", ["notice", "over"])
async def test_a_refusal_is_told_before_another_change_takes_its_place(
    tmp_path: Path, fails: str, in_a_turn: bool
) -> None:
    agent = await _agent_switches(tmp_path)
    agent.refused = "first"
    with _failing(agent, [fails]):
        assert await agent.end_turn()
        agent.running = in_a_turn
        with pytest.raises(SQLiteError):
            _ = await agent.configure({"model": "second"})
        opened = agent.harnesses.store.open_change(AGENT)
        assert opened is not None and opened.refused is not None
        assert agent.runs_on() == (Harness.CLAUDE_CODE, None)

    assert await agent.configure({"model": "second"}) == 200
    ((told, _wakes),) = agent.notices()
    assert "model first is not offered" in told
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CLAUDE_CODE, "second") and len(agent.notices()) == 1


async def test_a_refusal_that_cannot_be_told_yet_does_not_hold_the_next_turn(
    tmp_path: Path,
) -> None:
    agent = await _agent_switches(tmp_path)
    agent.refused, agent.running = "first", False
    with _failing(agent, ["notice"]):
        assert await _letters_of_the_next_turn(agent) == []
        assert agent.runs_on() == (Harness.CLAUDE_CODE, None) and agent.notices() == []


@pytest.mark.parametrize("released", [False, True])
async def test_only_the_last_letter_is_delivered(tmp_path: Path, released: bool) -> None:
    if released:
        agent = await _agent_switched_before_the_update(tmp_path)
    else:
        agent = await _user_switches(tmp_path)
        with _failing(agent, ["pin"]):
            # Its letter is written, and the switch is not made.
            assert not await agent.end_turn()
        agent.running = True
    assert await agent.configure({"model": "second"}, message="The new letter") == 200
    assert await agent.end_turn()
    assert agent.runs_on() == (Harness.CODEX, "second")
    (letter,) = await _letters_of_the_next_turn(agent)
    assert "The new letter" in letter and "Continue with the task" not in letter
