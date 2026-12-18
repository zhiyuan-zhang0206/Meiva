import asyncio
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.cluster.authority.tests.hosting_fixture import record_local
from services.agent_runner.agent_host.invocation.host_runtime.config import read_config

from .birth_fixture import birth_fixture

_TOKEN = "fixture-only-local-token-aaaaaaaaaaaaaaaa"  # noqa: S105
_RUNTIME = "/host-local/agents/runtime"
_HOST = "services.agent_runner.agent_host.invocation.host_runtime"
_HOST_LOG_LINE = TypeAdapter(dict[str, str | int | None])


@asynccontextmanager
async def _host(home: Path, config: Path, port: int) -> AsyncGenerator[httpx.AsyncClient]:
    with (home / "host.log").open("wb") as log:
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
                    pytest.fail("Host listener is unavailable")
                yield client
        except BaseException as error:
            error.add_note((home / "host.log").read_text(errors="replace")[-8000:])
            if (host_log := home / "logs" / "host.jsonl").is_file():
                error.add_note(host_log.read_text(errors="replace")[-8000:])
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


async def test_host_runtime_changes_live_and_survives_restart(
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

    async with _host(request.home, request.config, config.port) as client:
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
    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "low")
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": None})
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", None)
    assert request.config.read_text() == original
    _assert_two_starts_logged_to_the_host_log(request.home)


def _assert_two_starts_logged_to_the_host_log(home: Path) -> None:
    lines = [
        _HOST_LOG_LINE.validate_json(line)
        for line in (home / "logs" / "host.jsonl").read_text().splitlines()
    ]
    starts = [line for line in lines if str(line["msg"]).startswith("Agent Host starting")]
    assert len(starts) == 2
    assert len({line["boot_id"] for line in starts}) == 2
    assert {line["home"] for line in lines} == {str(home.resolve())}
    assert len({line["boot_id"] for line in lines}) == 2
    with closing(sqlite3.connect(f"file:{home / 'state' / 'host.db'}?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT boot_id, release FROM host_lifecycle").fetchall()
    assert {(line["boot_id"], line["release"]) for line in starts} == set(rows)
    assert "Agent Host starting" not in (home / "host.log").read_text(errors="replace")


async def _wait_for_launch(marker: Path) -> str:
    for _ in range(100):
        if marker.is_file() and (args := marker.read_text()):
            return args
        await asyncio.sleep(0.05)
    pytest.fail("Provider did not launch")


async def test_host_conflicts_with_runtime_change_during_an_actual_turn(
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

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        pin = {"harness": "claude_code", "model": "claude-hot-override", "reasoning_effort": "high"}
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": pin})
        assert reply.status_code == 200, reply.text
        reply = await client.post(
            "/host-local/inbox",
            json={
                "agent": agent,
                "operation_key": "node-send-v2:92a0a926-d188-4d2e-a856-c7d492265e2b",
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
    from services.agent_runner.agent_host.invocation.external.host_agy_writer import (
        HostAgyWriter,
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
    record_local(writes.node.node_database, writes.node.local_node, AGENT)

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
        HostAgyWriter(writes, now).reserve(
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
        json.dumps({"agent": str(agent), "inbox_id": first, "dry_run": True}).encode()
    )
    assert dry_status == 200
    assert json.loads(dry_raw)["status"] == "reconciliation_required"

    wakes.clear()
    status, raw, _ = await reconcile(
        json.dumps({"agent": str(agent), "inbox_id": first, "dry_run": False}).encode()
    )
    assert status == 200
    payload = json.loads(raw)
    assert payload["status"] == "failed" and payload["failure_reason"] == "interrupted"
    assert payload["dry_run"] is False and payload["session_id"] == "unconfirmed"
    assert wakes == [agent]
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        assert not provider_writer_pending(conn)

    async with adapter.resident_scope():
        admitted = await turns.run_next(agent)
    assert admitted is not None and admitted.inbox_id == second
    assert admitted.status is HostTurnStatus.COMPLETED
    assert admitted.result is not None
    assert await adapter.read_reply(agent, admitted.result) == "reply 1: queued turn after crash"


def test_a_host_whose_stderr_is_outside_its_home_refuses_to_start(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    foreign = tmp_path / "other" / "agent-host.err.log"
    foreign.parent.mkdir()
    with foreign.open("wb") as stderr:
        done = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                _HOST,
                "--home",
                str(home),
                "--config",
                str(home / "host.json"),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env={"PATH": os.defpath, "HOME": str(tmp_path)},
            timeout=120,
            check=False,
        )
    assert done.returncode == 2
    message = foreign.read_text()
    assert message.count("\n") == 1, message
    assert str(foreign.resolve()) in message
    assert str(home.resolve()) in message
    assert not (home / "logs").exists()
