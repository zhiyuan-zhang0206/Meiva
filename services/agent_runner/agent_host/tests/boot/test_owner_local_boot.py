import asyncio
import os
import sqlite3
import subprocess
import sys
from _thread import LockType
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.daemon.health import RouteHandler
from base.daemon.schedules.occurrence import ClaimRejectionReason, OccurrenceKey, OccurrenceRecord
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from services.agent_runner.agent_host.invocation.owner_boot import OwnerLocalBoot
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import (
    host_serving,
    take_instance_lock,
)
from services.agent_runner.agent_host.tests.boot.owner_local_boot_probe import (
    INBOUND_BODY,
    CommittedWake,
)

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


@asynccontextmanager
async def _serve(home: Path) -> AsyncGenerator[httpx.AsyncClient]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "services.agent_runner.agent_host.tests.boot.owner_local_boot_probe",
        str(home),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        port_line = await asyncio.wait_for(process.stdout.readline(), timeout=10)
        assert port_line.strip().isdigit()
        port = int(port_line.strip())
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            yield client
    finally:
        try:
            _, stderr = await asyncio.wait_for(process.communicate(b"\n"), timeout=10)
        except TimeoutError:
            process.kill()
            _ = await process.wait()
            raise
        assert process.returncode == 0, stderr.decode(errors="replace")


async def test_owner_ports_reopen_committed_inbox_and_wake(tmp_path: Path) -> None:
    for agent in (AGENT, OTHER_AGENT):
        (tmp_path / "state" / "agents" / str(agent)).mkdir(parents=True)
    async with _serve(tmp_path) as first:
        assert host_serving(tmp_path)
        installed = await first.post("/owner-local/test-install")
        assert installed.status_code == 200
        accepted = await first.post("/owner-local/test-inbox", content=INBOUND_BODY)
        assert accepted.status_code == 200
        assert accepted.json() == {"id": 1, "inserted": True}
    assert not host_serving(tmp_path)

    async with _serve(tmp_path) as second:
        replay = await second.post("/owner-local/test-inbox", content=INBOUND_BODY)
        assert replay.status_code == 200
        assert replay.json() == {"id": 1, "inserted": False}
    assert (tmp_path / "wakes").read_text().splitlines() == [str(AGENT), str(AGENT)]


def _start_gated_child(
    started_path: Path, register: Callable[[subprocess.Popen[bytes]], None]
) -> subprocess.Popen[bytes]:
    read_fd, write_fd = os.pipe()
    try:
        child = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "services.agent_runner.agent_host.tests.boot.owner_local_child",
                str(read_fd),
                str(started_path),
            ],
            pass_fds=(read_fd,),
            start_new_session=True,
        )
        register(child)
        assert os.write(write_fd, bytes([1])) == 1
        return child
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_schedule_start_records_claim_before_launch_and_freeze_blocks_next(tmp_path: Path) -> None:
    (tmp_path / "state" / "agents" / str(AGENT)).mkdir(parents=True)
    writers: list[OwnerLocalWrites] = []

    def capture(writes: OwnerLocalWrites) -> dict[tuple[str, str], RouteHandler]:
        writers.append(writes)
        return {}

    trust = verify_document(signed_membership())
    boot = OwnerLocalBoot(
        MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest),
        timeout_s=0,
        admit_inbound=lambda _principal, _agent: False,
        waker=CommittedWake(tmp_path),
        bind_routes=capture,
    )
    held = take_instance_lock(tmp_path)
    try:
        _ = boot.mount(held, local_node="mini", darwin=False)
        (writes,) = writers
        writes.append_membership(signed_membership())
        writes.activate(AGENT, (signed_origin(),))
        key = OccurrenceKey("schedule", datetime(2026, 12, 12, tzinfo=UTC))
        started_path = tmp_path / "child-ran"
        registered: list[tuple[OccurrenceRecord, int]] = []
        children: list[subprocess.Popen[bytes]] = []

        gate = writes.node.commit_gate
        assert isinstance(gate, LockType)

        def register(record: OccurrenceRecord) -> subprocess.Popen[bytes]:
            assert gate.locked()
            file = tmp_path / "state" / "agents" / str(AGENT) / "agent.db"
            with write_transaction(file, darwin=False, timeout_s=0) as conn:
                assert conn.execute("SELECT count(*) FROM schedule_occurrences").fetchone() == (1,)

            def enlist(child: subprocess.Popen[bytes]) -> None:
                children.append(child)
                assert not started_path.exists()
                registered.append((record, child.pid))

            return _start_gated_child(started_path, enlist)

        try:
            claim, handle = writes.start_occurrence(AGENT, key, start=register)
            assert claim.inserted and handle is not None
            assert not gate.locked()
            assert registered == [(claim.record, handle.pid)]
            writes.freeze_for_transfer(AGENT)
            later = OccurrenceKey("schedule", datetime(2026, 12, 13, tzinfo=UTC))
            denied, skipped = writes.start_occurrence(AGENT, later, start=register)
            assert denied.decision.reason is ClaimRejectionReason.FROZEN and skipped is None
            assert len(registered) == 1
            assert handle.wait(timeout=5) == 0 and started_path.is_file()
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    _ = child.wait(timeout=5)
    finally:
        held.close()


def test_mount_uses_the_locked_home_after_the_configured_alias_moves(tmp_path: Path) -> None:
    first_home = tmp_path / "first"
    second_home = tmp_path / "second"
    configured = tmp_path / "configured"
    configured.symlink_to(first_home, target_is_directory=True)
    first = take_instance_lock(configured)
    try:
        configured.unlink()
        configured.symlink_to(second_home, target_is_directory=True)
        second = take_instance_lock(configured)
        writers: list[OwnerLocalWrites] = []

        def capture(writes: OwnerLocalWrites) -> dict[tuple[str, str], RouteHandler]:
            writers.append(writes)
            return {}

        trust = verify_document(signed_membership())
        boot = OwnerLocalBoot(
            MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest),
            timeout_s=0,
            admit_inbound=lambda _principal, _agent: False,
            waker=CommittedWake(tmp_path),
            bind_routes=capture,
        )
        try:
            _ = boot.mount(first, local_node="mini", darwin=False)
            _ = boot.mount(second, local_node="mini", darwin=False)
            with pytest.raises(RuntimeError, match="already mounted"):
                _ = boot.mount(first, local_node="mini", darwin=False)
            for writes, home in zip(writers, (first_home, second_home), strict=True):
                assert writes.node.node_database == home / "state" / "node.db"
                writes.append_membership(signed_membership())
                assert writes.node.node_database.is_file()
        finally:
            second.close()
        with pytest.raises(RuntimeError, match="requires a held instance lock"):
            _ = boot.mount(second, local_node="mini", darwin=False)
    finally:
        first.close()


def test_replaced_instance_lock_cannot_claim_the_owner_mount(tmp_path: Path) -> None:
    held = take_instance_lock(tmp_path)
    try:
        lock_path = tmp_path / "run" / "agent_host.lock"
        _ = lock_path.rename(lock_path.with_suffix(".old"))
        lock_path.touch()
        with pytest.raises(RuntimeError, match="no longer matches"):
            _ = held.claim_owner_home()
    finally:
        held.close()
