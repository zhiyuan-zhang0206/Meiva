"""Crash, corruption, refusal, and state-preservation boundaries of Agent moves."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.config import ForkOrigin
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import read_roster_flags
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import wait_for
from meiva_meta_harness.agent_host.moving.source import MoveRefusedError, MoveUnfinishedError
from meiva_meta_harness.agent_host.moving.target import TargetHost
from meiva_meta_harness.agent_host.transfer.receive import BundleError
from meiva_meta_harness.agent_host.transfer.staging import MANIFEST_FILE
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

from .move_hosts import Direct, Machine, two_hosts

_SOURCE_FORK = UUID("0190d000-0000-7000-8000-0000000000bb")
_MARKER = b"payload-integrity-check"


def _turn_status(machine: Machine, inbox_id: int) -> str | None:
    with AGENT_DB.read(machine.agent_db(), timeout_s=2) as conn:
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    return None if turn is None else turn.status.value


async def _answered(machine: Machine, text: str) -> None:
    inbox_id = machine.accept(text)
    await wait_for(
        lambda: _turn_status(machine, inbox_id) == "completed", f"{text!r} was not answered"
    )


def _assert_source_running_and_target_clean(alpha: Machine, beta: Machine) -> None:
    entry = alpha.registry.entry(AGENT)
    assert entry is not None and entry.moving is None
    assert AGENT not in alpha.writes.paused
    assert AGENT in alpha.workers.active
    assert beta.registry.entry(AGENT) is None
    assert not list(beta.meiva_home.glob(".meiva-transfer-*"))
    transfers = beta.home / "state" / "transfer"
    assert not transfers.exists() or not list(transfers.iterdir())


class _FaultyBundle(Direct):
    """Truncates or corrupts the packed bundle while streaming into the real target."""

    def __init__(self, target: TargetHost, mode: str) -> None:
        super().__init__(target)
        self.mode = mode

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        chunks = list(bundle)
        if self.mode == "truncated":
            damaged: list[bytes] = chunks[: max(1, len(chunks) // 2)]
        else:
            damaged = []
            flipped = False
            for chunk in chunks:
                if not flipped and _MARKER in chunk:
                    pos = chunk.index(_MARKER)
                    mutated = bytearray(chunk)
                    mutated[pos] ^= 0xFF
                    damaged.append(bytes(mutated))
                    flipped = True
                else:
                    damaged.append(chunk)
            assert flipped, "payload marker not found in bundle"
        await self.target.receive(transfer_id, iter(damaged))


@pytest.mark.parametrize("mode", ["truncated", "corrupted"])
async def test_corrupted_or_truncated_transfer_leaves_source_running_and_target_clean(
    tmp_path: Path, mode: str
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        _ = (entry.workspace / "data.txt").write_bytes(_MARKER * 16)

        with pytest.raises(BundleError):
            await alpha.source.move(
                AGENT, "beta", "why", _FaultyBundle(beta.target, mode), lambda _: None
            )

        _assert_source_running_and_target_clean(alpha, beta)
        await _answered(alpha, "still here")


class _TamperAfterReceive(Direct):
    """Mutates target staging after `receive` finishes and before `activate` runs."""

    def __init__(self, target: TargetHost, beta: Machine, mode: str) -> None:
        super().__init__(target)
        self.beta = beta
        self.mode = mode

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        await super().receive(transfer_id, bundle)
        record = self.beta.home / "state" / "transfer" / transfer_id
        if self.mode == "foreign_destination":
            target_ws = self.beta.meiva_home / "spawned-workspaces" / str(AGENT)
            target_ws.mkdir(parents=True, exist_ok=True)
            _ = (target_ws / "foreign.txt").write_text("keep me", encoding="utf-8")
        elif self.mode == "incomplete_receive":
            (record / MANIFEST_FILE).unlink()
        elif self.mode == "missing_record":
            shutil.rmtree(record)


@pytest.mark.parametrize(
    ("mode", "match"),
    [
        ("foreign_destination", "beta refused"),
        ("incomplete_receive", "not completely received"),
    ],
)
async def test_target_refusal_after_pause_resumes_source_without_orphans(
    tmp_path: Path, mode: str, match: str
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")

        with pytest.raises(MoveRefusedError, match=match):
            await alpha.source.move(
                AGENT, "beta", "why", _TamperAfterReceive(beta.target, beta, mode), lambda _: None
            )

        _assert_source_running_and_target_clean(alpha, beta)
        if mode == "foreign_destination":
            foreign = beta.meiva_home / "spawned-workspaces" / str(AGENT) / "foreign.txt"
            assert foreign.read_text(encoding="utf-8") == "keep me"
        await _answered(alpha, "still here")


async def test_missing_transfer_on_target_keeps_source_held_until_cancelled(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")

        with pytest.raises(MoveUnfinishedError, match="neither the Agent nor the transfer"):
            await alpha.source.move(
                AGENT,
                "beta",
                "why",
                _TamperAfterReceive(beta.target, beta, "missing_record"),
                lambda _: None,
            )

        held = alpha.registry.entry(AGENT)
        assert held is not None and held.moving is not None
        with pytest.raises(NotCurrentHostError):
            _ = alpha.accept("blocked while held")

        await alpha.source.cancel(AGENT, Direct(beta.target), lambda _: None)
        _assert_source_running_and_target_clean(alpha, beta)
        await _answered(alpha, "after cancel")


async def test_receive_rejects_already_decided_transfer_id(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)
        [moved] = list((alpha.home / "state" / "moved").iterdir())
        transfer_id = moved.name

        with pytest.raises(ValueError, match="already decided"):
            await beta.target.receive(transfer_id, iter(()))

        assert not list(beta.meiva_home.glob(".meiva-transfer-*"))
        assert not (beta.home / "state" / "transfer" / transfer_id).exists()


async def test_fork_origin_and_roster_flags_survive_move(tmp_path: Path) -> None:
    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    async with two_hosts(tmp_path) as (alpha, beta):
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        origin = ForkOrigin(
            source_agent=_SOURCE_FORK,
            source_harness=Harness.CLAUDE_CODE,
            source_session_id="src-session-1",
            source_workspace=alpha.meiva_home / "src-workspace",
        )
        assert await alpha.workers.release(AGENT)
        alpha.workers.forget(AGENT)
        alpha.registry.remove(AGENT)
        forked_entry = entry.model_copy(update={"fork_origin": origin})
        alpha.registry.register(forked_entry)
        await alpha.workers.register(forked_entry)
        await _answered(alpha, "before")

        with AGENT_DB.write(alpha.agent_db(), darwin=False, timeout_s=2) as conn:
            _ = conn.execute(
                "INSERT INTO user_chat_visibility (singleton, hidden) VALUES (1, 0) "
                "ON CONFLICT(singleton) DO UPDATE SET hidden = 0"
            )
            _ = insert_schedule(
                conn,
                NewSchedule(
                    name="keep-alive",
                    description=None,
                    trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300),
                    action="message",
                    timeout_seconds=60,
                    next_fire_at=now,
                    created_by=f"agent:{AGENT}",
                    target_agent_uuid=str(AGENT),
                    message="ping",
                ),
                now=now,
            )
        alpha.writes.sync_roster_flags(AGENT)
        with HOST_DB.read(alpha.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {AGENT: (True, True)}

        await alpha.source.move(
            AGENT, "beta", "carry metadata", Direct(beta.target), lambda _: None
        )

        moved = beta.registry.entry(AGENT)
        assert moved is not None
        assert moved.fork_origin == origin
        with HOST_DB.read(alpha.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {}
        with HOST_DB.read(beta.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {AGENT: (True, True)}
        with AGENT_DB.read(beta.agent_db(), timeout_s=2) as conn:
            assert object_of(
                conn.execute("SELECT COUNT(*) FROM schedules WHERE enabled = 1").fetchone
            ) == (1,)


async def test_round_trip_move_restores_roster_flags_on_same_running_host(tmp_path: Path) -> None:
    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        with AGENT_DB.write(alpha.agent_db(), darwin=False, timeout_s=2) as conn:
            _ = conn.execute(
                "INSERT INTO user_chat_visibility (singleton, hidden) VALUES (1, 0) "
                "ON CONFLICT(singleton) DO UPDATE SET hidden = 0"
            )
            _ = insert_schedule(
                conn,
                NewSchedule(
                    name="round-trip",
                    description=None,
                    trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300),
                    action="message",
                    timeout_seconds=60,
                    next_fire_at=now,
                    created_by=f"agent:{AGENT}",
                    target_agent_uuid=str(AGENT),
                    message="ping",
                ),
                now=now,
            )
        alpha.writes.sync_roster_flags(AGENT)
        with HOST_DB.read(alpha.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {AGENT: (True, True)}

        await alpha.source.move(AGENT, "beta", "away", Direct(beta.target), lambda _: None)
        with HOST_DB.read(alpha.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {}
        with HOST_DB.read(beta.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {AGENT: (True, True)}

        # Move back while the exact same alpha HostLocalWrites instance is still running.
        await beta.source.move(AGENT, "alpha", "back", Direct(alpha.target), lambda _: None)
        with HOST_DB.read(beta.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {}
        with HOST_DB.read(alpha.home / "state" / "host.db", timeout_s=2) as conn:
            assert read_roster_flags(conn) == {AGENT: (True, True)}
        await _answered(alpha, "after return")
