import asyncio
import os
import shlex
import stat
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.host_runtime.config import read_config

from .birth_fixture import birth_fixture

_TOKEN = "fixture-only-local-token-aaaaaaaaaaaaaaaa"  # noqa: S105
_RUNTIME = "/host-local/agents/runtime"
_HOST = "services.agent_runner.agent_host.invocation.host_runtime"


@asynccontextmanager
async def _owner(home: Path, config: Path, port: int) -> AsyncGenerator[httpx.AsyncClient]:
    with (home / "owner.log").open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            _HOST,
            "--home",
            str(home),
            "--config",
            str(config),
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
            env={"HOME": str(home), "PATH": os.defpath},
        )
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=2, trust_env=False
            ) as client:
                for _ in range(200):
                    assert process.returncode is None
                    try:
                        reply = await client.get("/healthz")
                    except httpx.RequestError:
                        await asyncio.sleep(0.05)
                        continue
                    assert reply.status_code == 200
                    break
                else:
                    pytest.fail("Owner listener is unavailable")
                yield client
        except BaseException as error:
            error.add_note((home / "owner.log").read_text(errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    _ = await asyncio.wait_for(process.wait(), 15)
                except TimeoutError:
                    process.kill()
                    _ = await process.wait()
                    raise


async def _assert_roster(
    client: httpx.AsyncClient,
    harness: Harness,
    model: str,
    effort: str | None,
) -> None:
    reply = await client.post("/host-local/roster", json={})
    assert reply.status_code == 200, reply.text
    assert reply.json()["agents"][0]["harness"] == harness.value
    assert reply.json()["agents"][0]["host_model"] == {"model": model, "reasoning_effort": effort}


async def test_owner_runtime_changes_live_and_survives_restart(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = raw.local_token_file.write_text(_TOKEN)
    raw.local_token_file.chmod(0o600)
    config = raw.model_copy(
        update={
            "agents": [entry.model_copy(update={"model": "claude-fixture"})],
            "port": unused_tcp_port,
            "codex": raw.claude,
        }
    )
    original = config.model_dump_json()
    _ = request.config.write_text(original)
    agent = str(entry.agent)

    async with _owner(request.home, request.config, config.port) as client:
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": None})
        assert reply.status_code == 401
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", None)
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {"harness": "antigravity", "model": "gemini-4-neon"},
            },
        )
        assert reply.status_code == 400
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {
                    "harness": "codex",
                    "model": "gpt-6.3-astra",
                    "reasoning_effort": "xhigh",
                },
            },
        )
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CODEX, "gpt-6.3-astra", "xhigh")
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {"model": "gpt-6.2-sol", "reasoning_effort": "low"},
            },
        )
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "low")

    database = request.home / "state" / "runtime-overrides.sqlite3"
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    async with _owner(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "low")
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": None})
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", None)
    assert request.config.read_text() == original


async def _wait_for_launch(marker: Path) -> str:
    for _ in range(100):
        if marker.is_file() and (args := marker.read_text()):
            return args
        await asyncio.sleep(0.05)
    pytest.fail("Provider did not launch")


async def test_owner_conflicts_with_runtime_change_during_an_actual_turn(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = raw.local_token_file.write_text(_TOKEN)
    raw.local_token_file.chmod(0o600)
    executable = tmp_path / "claude"
    workspace = shlex.quote(str(entry.workspace))
    _ = executable.write_text(
        "#!/bin/sh\ncase \"$1\" in -v|--version) echo '2.1.322 (Claude Code)'; exit 0;; esac\n"
        f"cd {workspace} || exit 1\nprintf '%s\\n' \"$@\" > provider-args.tmp && mv provider-args.tmp provider-args\n"
        "while [ ! -e release-provider ]; do sleep 0.05; done\n"
    )
    executable.chmod(0o700)
    config = raw.model_copy(
        update={
            "port": unused_tcp_port,
            "claude": executable,
            "codex": raw.claude,
            "agents": [entry.model_copy(update={"harness": Harness.CODEX})],
        }
    )
    _ = request.config.write_text(config.model_dump_json())
    agent = str(entry.agent)

    async with _owner(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        pin = {"harness": "claude_code", "model": "claude-hot-override", "reasoning_effort": "high"}
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": pin})
        assert reply.status_code == 200, reply.text
        reply = await client.post(
            "/host-local/inbox",
            json={
                "agent": agent,
                "operation_key": "node-send-v2:0190a000-0000-4840-8b4d-71db5a30c58f",
                "content": "hold this turn",
            },
        )
        assert reply.status_code in (200, 202), reply.text
        reply_inbox = reply.json()["inbox_id"]
        try:
            args = await _wait_for_launch(entry.workspace / "provider-args")
            assert "claude-hot-override" in args
            for override in (None, {"model": "claude-midturn"}):
                reply = await client.post(_RUNTIME, json={"agent": agent, "override": override})
                assert reply.status_code == 409, reply.text
            await _assert_roster(client, Harness.CLAUDE_CODE, "claude-hot-override", "high")
        finally:
            cancelled = await client.post(
                "/host-local/cancel",
                json={
                    "agent": agent,
                    "inbox_id": str(reply_inbox),
                    "generation": 0,
                },
            )
            (entry.workspace / "release-provider").touch()
            assert cancelled.status_code == 200, cancelled.text


def test_runtime_overrides_migrates_legacy_table_idempotently(tmp_path: Path) -> None:
    import json
    import sqlite3

    from base.db.sqlite.write import read_transaction, write_transaction
    from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
        RuntimePin,
        RuntimeStore,
    )

    from .birth_fixture import birth_writer

    request, entry = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    writes = birth_writer(request, config)
    db_path = writes.node.node_database.with_name("runtime-overrides.sqlite3")
    pin_json = json.dumps({"harness": "claude_code", "model": "claude-legacy-pin"})

    with write_transaction(db_path, darwin=False, timeout_s=2) as conn:
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute(
            """
            CREATE TABLE owner_runtime_overrides (
                agent TEXT PRIMARY KEY,
                pin TEXT,
                switched INTEGER NOT NULL CHECK (switched IN (0, 1))
            ) STRICT
            """
        )
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute(
            "INSERT INTO owner_runtime_overrides (agent, pin, switched) VALUES (?, ?, 0)",
            (str(entry.agent), pin_json),
        )

    store = RuntimeStore(writes, config)
    _ = store.load()
    assert store.saved[entry.agent].pin == RuntimePin(
        harness=Harness.CLAUDE_CODE, model="claude-legacy-pin"
    )
    # Second load is idempotent.
    _ = RuntimeStore(writes, config).load()

    from base.host.boundary.untyped import object_sequence

    with read_transaction(db_path, timeout_s=2) as conn:
        tables = {
            row[0]
            for row in object_sequence(
                conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
            )
            if isinstance(row, tuple) and isinstance(row[0], str)
        }
        # domain-owner-ok: sqlite migration from legacy owner schema
        assert "owner_runtime_overrides" not in tables
        assert "host_runtime_overrides" in tables
        assert conn.execute(
            "SELECT agent, pin, switched FROM host_runtime_overrides"
        ).fetchall() == [(str(entry.agent), pin_json, 0)]

    with (
        pytest.raises(sqlite3.OperationalError),
        read_transaction(db_path, timeout_s=2) as conn,
    ):
        # domain-owner-ok: sqlite migration from legacy owner schema
        _ = conn.execute("SELECT 1 FROM owner_runtime_overrides")


async def _seed_reconcile_agy_routes(
    tmp_path: Path,
):
    from datetime import UTC, datetime
    from hashlib import blake2s
    from threading import Lock
    from uuid import UUID, uuid5

    from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
    from base.clock.tests.fakes import system_clock
    from base.cluster.authority.peer_contract.membership_store import MembershipLog
    from base.cluster.authority.peer_contract.tests.signing import (
        AGENT,
        CLUSTER,
        KEYS,
        public_key,
        signed_membership,
        signed_origin,
        verify_document,
    )
    from services.agent_runner.agent_host.invocation.external.host_agy_background import (
        HostAgyBackground,
    )
    from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
    from services.agent_runner.agent_host.invocation.host_local import (
        HostLocalNode,
        HostLocalWrites,
    )
    from services.agent_runner.agent_host.invocation.host_runtime.peer.live_chat import (
        LiveChatWatch,
    )
    from services.agent_runner.agent_host.invocation.host_runtime.routes import LocalRoutes
    from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
    from services.agent_runner.agent_host.invocation.host_turn_types import (
        HostTurnInput,
        HostTurnResult,
        HostTurnStatus,
    )
    from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig

    home = tmp_path.resolve()
    (home / str(AGENT)).mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    wakes: list[UUID] = []

    class _RecordingWake:
        def wake(self, agent: UUID) -> None:
            wakes.append(agent)

    node = HostLocalNode(home, home / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _RecordingWake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))

    fixture = Path(__file__).parents[2] / "provider/tests/host_agy_cli.py"
    executable = home / "agy"
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    (home / "multi-step").touch()
    _ = (home / "reply-blocks.json").write_text(
        '["MEIVA_HIDE_FROM_USER\\nprivate", "MEIVA_DISPLAY_TO_USER\\nreply 1: queued turn after crash"]'
    )
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        home,
        {"HOME": str(home)},
        executable,
        home,
        user_delivery_mode="prefix",
    )

    def submit(content: str) -> int:
        key = UUID(bytes=blake2s(content.encode(), digest_size=16).digest(), version=4)
        return writes.accept(
            InboundRequest(
                AGENT,
                0,
                OriginPrincipal("operator:fixture"),
                OperationKey(f"node-send-v2:{key}"),
                "chat",
                content,
            )
        ).receipt.inbox_id

    first, second = submit("crashed first agy turn"), submit("queued turn after crash")

    def now() -> datetime:
        return datetime(2026, 12, 13, tzinfo=UTC)

    async def reserve_and_crash(turn: HostTurnInput) -> HostTurnResult:
        HostAgyBackground(writes, now, {AGENT: home}).reserve(
            AGENT, 0, uuid5(AGENT, turn.inbound.receipt.inbox_operation_id)
        )
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        _ = await HostTurnExecutor(writes, reserve_and_crash, now).run_next(AGENT)

    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=system_clock())
    turns = HostTurnExecutor(writes, adapter.run_turn, now, adapter.read_reply)
    recovered = turns.recover(AGENT)
    assert recovered is not None and recovered.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert adapter.recover_startup(AGENT) is True

    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.ANTIGRAVITY},
        OriginPrincipal(f"operator:{CLUSTER}"),
        {},
        0,
        {},
        {},
        watch=LiveChatWatch([AGENT], "a" * 32),
        interrupt_reconciliation=adapter.reconcile_agy_turn,
    )
    return AGENT, writes, adapter, turns, routes, wakes, first, second


async def test_local_routes_reconcile_unsticks_antigravity_turn_and_wakes_next_turn(
    tmp_path: Path,
) -> None:
    import json

    from base.agents.runtime_events.host_provider_writer import provider_writer_pending
    from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnStatus

    agent, writes, adapter, turns, routes, wakes, first, second = await _seed_reconcile_agy_routes(
        tmp_path
    )
    reconcile = routes.build(None)[("POST", "/host-local/reconcile")]

    dry_status, dry_raw, _ = await reconcile(
        json.dumps(
            {"agent": str(agent), "inbox_id": first, "generation": 0, "dry_run": True}
        ).encode()
    )
    assert dry_status == 200
    assert json.loads(dry_raw)["status"] == "reconciliation_required"

    wakes.clear()
    status, raw, _ = await reconcile(
        json.dumps(
            {"agent": str(agent), "inbox_id": first, "generation": 0, "dry_run": False}
        ).encode()
    )
    assert status == 200
    payload = json.loads(raw)
    assert payload["status"] == "failed" and payload["failure_reason"] == "interrupted"
    assert payload["dry_run"] is False and payload["session_id"] == "unconfirmed"
    assert wakes == [agent]
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        assert not provider_writer_pending(conn)

    admitted = await turns.run_next(agent)
    assert admitted is not None and admitted.inbox_id == second
    assert admitted.status is HostTurnStatus.COMPLETED
    assert admitted.result is not None
    assert await adapter.read_reply(agent, admitted.result) == "reply 1: queued turn after crash"
