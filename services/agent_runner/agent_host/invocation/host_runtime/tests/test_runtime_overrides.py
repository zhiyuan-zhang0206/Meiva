import asyncio
import hashlib
import json
import os
import stat
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import TypeAdapter

from base.agents.history.live_timeline import LiveTimelineEntry, LiveTimelinePage
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_roster import AgentRoster
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance, SubscriptionWindow
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.host.private_storage import write_private_bytes
from services.agent_runner.agent_host.invocation.host_runtime.config import read_config

from .birth_fixture import birth_fixture, birth_writer, write_host_config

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


async def _wait_for_handoff_turn(
    client: httpx.AsyncClient, agent: str, *, statuses: set[str]
) -> int:
    async with asyncio.timeout(8):
        while True:
            response = await client.post(
                "/host-local/timeline", json={"agent": agent, "order": "desc"}
            )
            assert response.status_code == 200, response.text
            for entry in response.json()["entries"]:
                if "Harness switched from" in entry["input"] and entry["status"] in statuses:
                    return int(entry["inbox_id"])
            await asyncio.sleep(0.05)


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
    write_host_config(request, config)
    original = request.config.read_text()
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
        _ = await _wait_for_handoff_turn(client, agent, statuses={"failed", "completed"})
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
    _ = executable.write_text(
        f"#!{sys.executable}\n"
        + """import json
import sys
import time
from pathlib import Path

if sys.argv[1] in ("-v", "--version"):
    print("2.1.322 (Claude Code)")
    sys.exit(0)

Path("provider-args").write_text("\\n".join(sys.argv[1:]))
for line in sys.stdin:
    frame = json.loads(line)
    if frame["type"] == "user":
        Path("provider-input.tmp").write_text(line)
        Path("provider-input.tmp").replace("provider-input")
        break
    print(
        json.dumps({
            "type": "control_response",
            "response": {
                "subtype": "success", "request_id": frame["request_id"], "response": {},
            },
        }),
        flush=True,
    )

while not Path("release-provider").exists():
    time.sleep(0.05)
"""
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
    write_host_config(request, config)
    agent = str(entry.agent)

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        pin = {"harness": "claude_code", "model": "claude-hot-override", "reasoning_effort": "high"}
        letter = (" \nGoal: " + '"' * 36 + "\u72b6\u6001\u5df2\u786e\u8ba4\u3002\r\n") * 900
        assert len(json.dumps(letter).encode()) > 64 * 1024
        reply = await client.post(
            _RUNTIME, json={"agent": agent, "override": pin, "message": letter}
        )
        assert reply.status_code == 200, reply.text
        reply_inbox = await _wait_for_handoff_turn(client, agent, statuses={"running"})
        try:
            args = await _wait_for_launch(entry.workspace / "provider-args")
            assert "claude-hot-override" in args
            raw_input = await _wait_for_launch(entry.workspace / "provider-input")
            assert json.dumps(letter)[1:-1] in raw_input
            assert "Harness handoff from MMH" in raw_input
            database = request.home / "state" / "runtime-overrides.sqlite3"
            with read_transaction(database, timeout_s=3) as conn:
                assert conn.execute(
                    "SELECT count(*) FROM host_runtime_overrides WHERE pin LIKE '%Goal: %'"
                ).fetchone() == (0,)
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
    from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
    from services.agent_runner.agent_host.invocation.external.host_agy_writer import (
        HostAgyWriter,
    )
    from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
    from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
        ProjectionReader,
    )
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
    wakes: list[UUID] = []

    class _RecordingWake:
        def wake(self, agent: UUID) -> None:
            wakes.append(agent)

    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 0, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _RecordingWake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)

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
            AGENT, uuid5(AGENT, turn.inbound.receipt.inbox_operation_id)
        )
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        _ = await HostTurnExecutor(writes, reserve_and_crash, now).run_next(AGENT)

    from services.agent_runner.agent_host.invocation.external.host_harness_proofs import (
        HostHarnessProofs,
    )

    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=system_clock())
    proofs = HostHarnessProofs({AGENT: config}, writes, clock=system_clock())

    async def unused_execute(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("unexpected old host turn execution")

    turns = HostTurnExecutor(writes, unused_execute, now, proofs.read_reply)
    recovered = turns.recover(AGENT)
    assert recovered is not None and recovered.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert adapter.recover_startup(AGENT) is True

    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.ANTIGRAVITY},
        OriginPrincipal(f"operator:{CLUSTER}"),
        projection=ProjectionReader(writes, now=now),
        watch=LiveChatWatch([AGENT], "a" * 32),
        interrupt_reconciliation=adapter.reconcile_agy_turn,
    )
    return AGENT, writes, adapter, turns, routes, wakes, first, second


async def test_local_routes_reconcile_unsticks_antigravity_turn_and_wakes_next_turn(
    tmp_path: Path,
) -> None:
    import json

    from base.agents.runtime_events.host_provider_writer import provider_writer_pending

    agent, writes, adapter, _turns, routes, wakes, first, second = await _seed_reconcile_agy_routes(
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

    from base.db.sqlite.write import read_transaction
    from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import (
        DeliveryService,
    )
    from services.agent_runner.agent_host.invocation.host_turn_types import (
        ProjectedTurn,
        ProjectedTurnStatus,
    )
    from services.agent_runner.agent_host.invocation.settlement.delivery_projection import (
        RecordProfile,
    )
    from services.agent_runner.agent_host.invocation.settlement.projection_store import (
        read_projected_turn_for_inbox,
    )

    async def deliver_second() -> tuple[ProjectedTurn | None, str | None]:
        wake, stop = asyncio.Event(), asyncio.Event()
        service = DeliveryService(
            writes,
            system_clock(),
            adapter,
            profiles=lambda _agent, harness: RecordProfile(
                harness,  # pyright: ignore[reportArgumentType]
                provider_home=tmp_path.resolve(),
                workspace=tmp_path.resolve(),
            ),
            sender_lookup=lambda _agent: lambda _uuid: (None, None),
        )
        worker = asyncio.create_task(service.run_inbox(agent, wake, stop))
        try:
            wake.set()
            for _ in range(300):
                with read_transaction(
                    writes.node.agent_state_dir / str(agent) / "agent.db", timeout_s=2
                ) as conn:
                    turn = read_projected_turn_for_inbox(conn, second)
                if turn is not None:
                    return turn, await asyncio.to_thread(service.read_reply, agent, second)
                await asyncio.sleep(0.02)
            return None, None
        finally:
            stop.set()
            wake.set()
            worker.cancel()
            _ = await asyncio.gather(worker, return_exceptions=True)

    async with adapter.resident_scope():
        delivered, reply = await deliver_second()
    assert delivered is not None and delivered.status is ProjectedTurnStatus.COMPLETED
    assert reply == "reply 1: queued turn after crash"


def _write_subscription_window(home: Path, account: str, remaining: float, reset: datetime) -> None:
    now = system_clock().now()
    reading = SubscriptionBalance(
        node="mini",
        provider="claude",
        account=account,
        observed_at=now,
        expires_at=now + timedelta(minutes=30),
        windows=(
            SubscriptionWindow(
                name="session",
                remaining_percent=remaining,
                resets_at=reset,
            ),
        ),
    )
    write_private_bytes(
        home / "subscription-balances" / f"claude-{account}.json",
        reading.model_dump_json().encode(),
    )


async def test_quota_reading_switches_both_agents_on_the_account_and_survives_restart(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = raw.local_token_file.write_text(_TOKEN)
    raw.local_token_file.chmod(0o600)
    other_workspace = entry.workspace.with_name("second-agent")
    other_workspace.mkdir()
    other = entry.model_copy(
        update={
            "agent": OTHER_AGENT,
            "workspace": other_workspace,
        }
    )
    agy = tmp_path / "agy"
    _ = agy.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = models ]; then echo 'gemini-3.1-pro-high  Gemini fixture'; exit 0; fi\n"
        "exit 7\n"
    )
    agy.chmod(0o700)
    account = "subscription-a"
    config = raw.model_copy(
        update={
            "agents": [entry, other],
            "port": unused_tcp_port,
            "antigravity": agy,
            "subscription_balances": (SubscriptionAccount(provider="claude", account=account),),
        }
    )
    write_host_config(request, config)

    expected = dict.fromkeys((str(entry.agent), str(other.agent)), "antigravity")
    reset = system_clock().now() + timedelta(hours=1)
    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        for agent in (entry.agent, other.agent):
            response = await client.post(
                _RUNTIME,
                json={
                    "agent": str(agent),
                    "override": {
                        "model": "claude-fixture",
                        "quota_fallback": [
                            {"harness": "codex", "model": "gpt-6.3-astra"},
                            {
                                "harness": "antigravity",
                                "model": "gemini-3.1-pro",
                                "reasoning_effort": "high",
                            },
                        ],
                    },
                },
            )
            assert response.status_code == 200, response.text
        assert await _read_quota_roster(client) == dict.fromkeys(expected, "claude_code")
        _write_subscription_window(request.home, account, 0, reset)
        for _ in range(240):
            if await _read_quota_roster(client) == expected:
                break
            await asyncio.sleep(0.05)
        assert await _read_quota_roster(client) == expected
        for agent in expected:
            await _assert_single_switch(client, agent)

    _write_subscription_window(request.home, account, 100, reset)
    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        assert await _read_quota_roster(client) == expected
        for agent in expected:
            await _assert_single_switch(client, agent)


@asynccontextmanager
async def _quota_host(
    tmp_path: Path, port: int, remaining: float, reset: datetime
) -> AsyncGenerator[tuple[httpx.AsyncClient, str, Path]]:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = raw.local_token_file.write_text(_TOKEN)
    raw.local_token_file.chmod(0o600)
    fixture = Path(__file__).parents[2] / "provider/tests/host_claude_cli.py"
    executable = tmp_path / "claude"
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    config = raw.model_copy(update={"agents": [entry], "claude": executable, "port": port})
    write_host_config(request, config)
    agent = str(entry.agent)
    _write_subscription_window(request.home, "claude", remaining, reset)
    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        if reset <= system_clock().now():
            # An undelivered synthetic chat from the previous implementation.
            writes = await asyncio.to_thread(birth_writer, request, config)
            _ = await asyncio.to_thread(
                writes.accept,
                InboundRequest(
                    entry.agent,
                    OriginPrincipal("system"),
                    OperationKey("quota-warning:old"),
                    "chat",
                    "Previous window warning",
                    None,
                ),
            )
        yield client, agent, request.home


async def test_quota_warning_at_crossing_reaches_a_running_turn(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    reset = system_clock().now() + timedelta(hours=1)
    async with _quota_host(tmp_path, unused_tcp_port, 100, reset) as (client, agent, home):
        await _send_quota_chat(client, agent, "fixture interruptible wait")
        _ = await _await_quota_entry(client, agent, "fixture interruptible wait", "running")
        _write_subscription_window(home, "claude", 9, reset)
        warning = await _await_quota_warning(client, agent)
        assert warning.status == "received"
        history = await _read_quota_timeline(client, agent)
        entries = _inbox_entries(history)
        assert [row.input for row in entries if row.status == "running"] == [
            "fixture interruptible wait"
        ]
        assert len(entries) == 2


@pytest.mark.parametrize("when", ["at_start", "after_reset", "exhausted"])
async def test_quota_warning_waits_for_a_claim_before_reset(
    tmp_path: Path, unused_tcp_port: int, when: str
) -> None:
    reset = system_clock().now() + timedelta(hours=-1 if when == "after_reset" else 1)
    remaining = 0 if when == "exhausted" else 9
    async with _quota_host(tmp_path, unused_tcp_port, remaining, reset) as (client, agent, _):
        await asyncio.sleep(1.1)
        history = await _read_quota_timeline(client, agent)
        assert all(
            row.input == "Previous window warning" and row.status == "received"
            for row in _inbox_entries(history)
        )

        await _send_quota_chat(client, agent, "first real turn")
        first = await _await_quota_entry(client, agent, "first real turn", "completed")
        await _send_quota_chat(client, agent, "next real turn")
        second = await _await_quota_entry(client, agent, "next real turn", "completed")
        history = await _read_quota_timeline(client, agent)
        warnings = [row for row in _inbox_entries(history) if row.kind == "quota_warning"]
        if when == "at_start":
            assert len(warnings) == 1 and warnings[0].status == "received"
            assert first.reply is not None and "has used 91%" in first.reply
        else:
            assert not warnings
            assert first.reply == "reply 1: first real turn"
        assert second.reply == "reply 2: next real turn"
        assert await _read_quota_roster(client) == {agent: "claude_code"}


async def _send_quota_chat(client: httpx.AsyncClient, agent: str, text: str) -> None:
    result = await client.post(
        "/host-local/inbox",
        json={
            "agent": agent,
            "operation_key": f"{NODE_SEND_OPERATION_PREFIX}{uuid4()}",
            "content": text,
        },
    )
    assert result.is_success, result.text


async def _await_quota_entry(
    client: httpx.AsyncClient, agent: str, text: str, status: str
) -> LiveTimelineEntry:
    for _ in range(160):
        history = await _read_quota_timeline(client, agent)
        for item in _inbox_entries(history):
            if item.input == text and item.status == status:
                return item
        await asyncio.sleep(0.05)
    pytest.fail(f"Expected {status} fixture chat: {text}")


async def _read_quota_roster(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post("/host-local/roster", json={})
    assert response.status_code == 200, response.text
    return {
        str(row.agent): row.harness
        for row in AgentRoster.model_validate_json(response.content).agents
    }


async def _read_quota_timeline(client: httpx.AsyncClient, agent: str) -> LiveTimelinePage:
    response = await client.post("/host-local/timeline", json={"agent": agent, "order": "desc"})
    assert response.status_code == 200, response.text
    return LiveTimelinePage.model_validate_json(response.content)


def _inbox_entries(page: LiveTimelinePage) -> list[LiveTimelineEntry]:
    return [entry for entry in page.entries if isinstance(entry, LiveTimelineEntry)]


async def _await_quota_warning(client: httpx.AsyncClient, agent: str) -> LiveTimelineEntry:
    for _ in range(240):
        history = await _read_quota_timeline(client, agent)
        for item in _inbox_entries(history):
            if item.kind == "quota_warning" and "has used 91%" in item.input:
                return item
        await asyncio.sleep(0.05)
    pytest.fail("The near-limit warning did not reach the timeline")


async def _assert_single_switch(client: httpx.AsyncClient, agent: str) -> None:
    history = await _read_quota_timeline(client, agent)
    entries = _inbox_entries(history)
    assert all(row.status == "received" for row in entries)
    assert (
        sum("Harness switched from claude_code to antigravity" in row.input for row in entries) == 1
    )


async def test_attached_home_boot_and_restart_keep_managed_runtime_disabled(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = raw.local_token_file.write_text(_TOKEN)
    raw.local_token_file.chmod(0o600)
    launched = request.home / "agy-launched"
    executable = request.home / "agy-fixture"
    _ = executable.write_text(
        '#!/bin/sh\nif [ "$1" = "-p" ] && [ "$2" = "/usage" ]; then exit 0; fi\n'
        f": > '{launched}'\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    config = raw.model_copy(
        update={
            "agents": [entry.model_copy(update={"harness": Harness.ANTIGRAVITY})],
            "port": unused_tcp_port,
            "antigravity": executable,
        }
    )
    write_host_config(request, config)
    writes = birth_writer(request, config)
    (writes.node.agent_state_dir / str(entry.agent)).mkdir()
    writes.activate(entry.agent)
    schema = Path(__file__).resolve().parents[6] / "db" / "schema.sql"
    with writes.local_turn_transaction(entry.agent, write=True) as (conn, _):
        for ddl in schema.read_text(encoding="utf-8").split(";"):
            if ddl.strip():
                _ = conn.execute(ddl)
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            (
                "a" * 32,
                hashlib.sha256(b"test-pairing").digest(),
                "cascade",
                "/fixture/transcript_full.jsonl",
            ),
        )
    _ = writes.accept(
        InboundRequest(
            entry.agent,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey("pending"),
            "message",
            "the attached client owns this",
        )
    )
    agent = str(entry.agent)
    for _ in range(2):
        async with _host(request.home, request.config, config.port) as client:
            client.headers["Authorization"] = f"Bearer {_TOKEN}"
            roster = await client.post("/host-local/roster", json={})
            assert roster.status_code == 200, roster.text
            assert roster.json()["agents"][0]["harness"] == "antigravity"
            configure = await client.post(_RUNTIME, json={"agent": agent, "override": None})
            assert configure.status_code == 409, configure.text
            cancelled = await client.post(
                "/host-local/cancel", json={"agent": agent, "inbox_id": "1"}
            )
            assert cancelled.status_code == 409, cancelled.text
            for route in ("reconcile", "settle"):
                response = await client.post(
                    f"/host-local/{route}", json={"agent": agent, "inbox_id": 1, "dry_run": False}
                )
                assert response.status_code == 409, response.text
    assert not launched.exists()
    with writes.local_turn_transaction(entry.agent, write=False) as (conn, _):
        assert (
            conn.execute("SELECT 1 FROM sqlite_schema WHERE name='host_turns'").fetchone() is None
        )
