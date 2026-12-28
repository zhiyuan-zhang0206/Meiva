"""What a move leaves behind when a step of it fails, is given up or is cut short by a kill."""

from __future__ import annotations

import asyncio
import io
import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from meiva_meta_harness.agent_host.moving.contracts import AbandonRequest
from meiva_meta_harness.agent_host.moving.source import MoveRefusedError, MoveUnfinishedError
from meiva_meta_harness.agent_host.transfer.manifest import Destination, Root
from meiva_meta_harness.agent_host.transfer.pack import PackItem, pack
from meiva_meta_harness.agent_host.transfer.receive import BundleError, receive
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.host import HOST_DB

from .move_hosts import Direct, Machine, two_hosts

_TRANSFER = "0123456789abcdef0123456789abcdef"


def _host_sql(machine: Machine, statement: str) -> None:
    with HOST_DB.write(machine.home / "state" / "host.db", darwin=False, timeout_s=2) as conn:
        _ = conn.execute(statement)


def _left_of_transfers(machine: Machine) -> list[Path]:
    """Every staged copy and transfer record on this Host."""
    transfers = machine.home / "state" / "transfer"
    return [
        *machine.meiva_home.rglob(".meiva-transfer-*"),
        *machine.user_home.rglob(".meiva-transfer-*"),
        *(transfers.iterdir() if transfers.exists() else ()),
    ]


async def test_a_move_finishes_after_the_target_could_not_register_the_agent(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        _host_sql(
            beta,
            "CREATE TRIGGER fault BEFORE INSERT ON host_registry_documents "
            "WHEN NEW.name LIKE 'move:%' BEGIN SELECT RAISE(ABORT, 'fault'); END",
        )
        with pytest.raises(MoveUnfinishedError, match="fault"):
            await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)
        assert beta.agent_db().exists() and beta.registry.entry(AGENT) is None
        _host_sql(beta, "DROP TRIGGER fault")

        await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)

        assert alpha.registry.entry(AGENT) is None
        assert AGENT in beta.workers.active
        assert _left_of_transfers(beta) == []


@pytest.mark.parametrize("failing", ["the reply", "the commit"])
async def test_what_was_sent_is_taken_back_when_the_move_is_not_committed(
    tmp_path: Path, failing: str
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        target = Direct(beta.target)
        if failing == "the reply":
            target = Direct(beta.target, fail="receive", after=True)
        else:
            _host_sql(
                alpha,
                "CREATE TRIGGER fault BEFORE UPDATE ON host_agent_registry "
                "BEGIN SELECT RAISE(ABORT, 'fault'); END",
            )
        with pytest.raises(Exception, match=r"lost|fault"):
            await alpha.source.move(AGENT, "beta", "why", target, lambda _: None)

        assert _left_of_transfers(beta) == []
        assert AGENT in alpha.workers.active and AGENT not in alpha.writes.paused


async def test_a_transfer_given_up_while_it_is_received_leaves_nothing(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (_, beta):
        items: list[PackItem] = []
        for name in ("first", "second"):
            source = tmp_path / name
            source.mkdir()
            _ = (source / "file").write_text(name)
            items.append(PackItem(source, Destination(root=Root.MEIVA_HOME, path=name)))
        half, go_on = threading.Event(), threading.Event()

        def stalling() -> Iterator[bytes]:
            for chunk in pack(_TRANSFER, items):
                if b"items/1" in chunk and not half.is_set():
                    half.set()
                    assert go_on.wait(10)
                yield chunk

        receiving = asyncio.create_task(beta.target.receive(_TRANSFER, stalling()))
        assert await asyncio.to_thread(half.wait, 10)
        reply = await beta.target.abandon(AbandonRequest(agent=AGENT, transfer_id=_TRANSFER))
        go_on.set()
        with pytest.raises(ConnectionAbortedError, match="given up"):
            await receiving

        assert not reply.accepted
        assert _left_of_transfers(beta) == []


async def test_a_host_start_removes_what_a_killed_host_was_sending_or_receiving(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (_, beta):
        source = tmp_path / "source"
        source.mkdir()
        _ = (source / "file").write_text("x")
        item = PackItem(source, Destination(root=Root.MEIVA_HOME, path="arrived"))
        transfers = beta.home / "state" / "transfer"

        def take(transfer: str, *, cut: bool) -> None:
            bundle = b"".join(pack(transfer, [item]))
            _ = receive(
                io.BytesIO(bundle[:4096] if cut else bundle),
                transfer_id=transfer,
                roots=beta.target.roots,
                record=transfers / transfer,
            )

        complete, partial = "a" * 32, "b" * 32
        take(complete, cut=False)
        with pytest.raises(BundleError):
            take(partial, cut=True)
        (transfers / "out-cc" / "agent").mkdir(parents=True)
        assert len(_left_of_transfers(beta)) == 5

        beta.target.clear_interrupted()

        # The source of a complete one may have committed the move, and will ask for it.
        assert sorted(path.name for path in _left_of_transfers(beta)) == [
            f".meiva-transfer-{complete}-0",
            complete,
        ]


async def test_a_workspace_that_is_a_symlink_is_refused_before_the_agent_is_stopped(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        elsewhere = tmp_path / "other-disk"
        _ = entry.workspace.rename(elsewhere)
        entry.workspace.symlink_to(elsewhere)
        lane = alpha.workers.lanes[AGENT]

        with pytest.raises(MoveRefusedError, match="symlink"):
            await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)

        assert alpha.workers.lanes[AGENT] is lane


async def test_special_files_beside_the_agents_database_do_not_stop_a_move(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        os.mkfifo(alpha.agent_db().parent / "pipe")
        await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)
        assert beta.registry.entry(AGENT) is not None
