"""Startup recovery on the delivery loop: record-tail projection and redelivery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid5

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session import BackgroundItem
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    startup_external_scan,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessOutcomeStatus,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_runtime.serve.startup import (
    recover_startup,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)

_SESSION = "00000000-0000-4000-b000-00000000f028"


def _now() -> datetime:
    return datetime(2026, 12, 16, tzinfo=UTC)


class _Wake:
    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.loop = asyncio.get_running_loop()

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        _ = self.loop.call_soon_threadsafe(self.event.set)


def _host(path: Path, wake: _Wake) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(exist_ok=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, wake)
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _inbound(text: str) -> InboundRequest:
    return InboundRequest(
        AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
    )


def _record_row(
    kind: str,
    uuid: str,
    parent: str | None,
    content: object,
    *,
    message_id: str,
    stop_reason: str | None = None,
    block: int = 0,
) -> dict[str, object]:
    common = {"sessionId": _SESSION, "isSidechain": False, "timestamp": _now().isoformat()}
    message: dict[str, object] = {
        "role": "assistant" if kind == "assistant" else "user",
        "content": content,
    }
    if kind == "assistant":
        message |= {
            "id": message_id,
            "model": "claude-fixture",
            "stop_reason": stop_reason,
        }
    row: dict[str, object] = {
        **common,
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "message": message,
    }
    if kind == "assistant":
        row["apiBlockIndex"] = block
    return row


def _write_turn(
    path: Path,
    input_key: str,
    text: str,
    *,
    closed: bool = True,
) -> None:
    input_id = key_uuid(input_key)
    rows: list[dict[str, object]] = [
        _record_row("user", input_id, None, [{"type": "text", "text": text}], message_id="")
    ]
    if closed:
        final_id, end_id = (str(uuid5(UUID(input_id), suffix)) for suffix in ("final", "end"))
        message_id = f"msg_{final_id}"
        rows.extend(
            (
                _record_row(
                    "assistant",
                    final_id,
                    input_id,
                    [{"type": "text", "text": f"{DISPLAY_TO_USER}\n{text} reply"}],
                    message_id=message_id,
                ),
                _record_row(
                    "assistant",
                    end_id,
                    final_id,
                    [{"type": "thinking", "thinking": "private"}],
                    message_id=message_id,
                    stop_reason="end_turn",
                    block=1,
                ),
            )
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")


class _Driver:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: object = None,
    ) -> HarnessTurnOutcome:
        del draft, on_work_step
        self.calls.append(request.key)
        return HarnessTurnOutcome(
            HarnessOutcomeStatus.COMPLETED,
            "claude_code",
            session_id=_SESSION,
            provider_turn_id="redelivered-turn",
        )

    def interrupt(self, agent: UUID) -> bool:
        del agent
        return False

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        del agent
        return ()

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        del agent
        return ()


def _profiles(config: HostHarnessConfig) -> Callable[[UUID, str], RecordProfile]:
    def profile_for(_agent: UUID, harness: str) -> RecordProfile:
        return RecordProfile(
            harness,  # pyright: ignore[reportArgumentType]
            provider_home=config.provider_home,
            workspace=config.workspace,
            fallback_model="claude-fixture",
        )

    return profile_for


def _service(
    writes: HostLocalWrites,
    driver: _Driver,
    config: HostHarnessConfig,
) -> DeliveryService:
    return DeliveryService(
        writes,
        system_clock(),
        driver,
        profiles=_profiles(config),
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )


async def _recover(writes: HostLocalWrites, config: HostHarnessConfig) -> None:
    source = ExternalRecordSource("claude_code", config.provider_home, config.workspace)

    def startup_observations(agent: UUID, keys: tuple[str, ...]):
        del agent, keys
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            scan = startup_external_scan(conn, source, now=_now())
        return scan.turns, scan.gaps

    await recover_startup(
        writes,
        system_clock(),
        _profiles(config),
        None,
        startup_observations,
        AGENT,
    )


def _config(home: Path) -> HostHarnessConfig:
    provider, workspace = home / "claude", home / "workspace"
    provider.mkdir()
    workspace.mkdir()
    return HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        {"HOME": str(home)},
        home / "never-launch",
        provider,
    )


def _record_path(config: HostHarnessConfig) -> Path:
    return project_record_path(config.provider_home, config.workspace, _SESSION)


async def test_startup_projects_a_closed_delivered_turn_and_does_not_redeliver(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    wake = _Wake()
    writes = _host(home, wake)
    config = _config(home)
    inbox_id = writes.accept(_inbound("Completed before the host crashed")).receipt.inbox_id
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key([inbox_id])
        record_delivery_batch(conn, key, [inbox_id], created_at=_now().isoformat())
    _write_turn(_record_path(config), key, "Completed before the host crashed")

    driver = _Driver()
    service = _service(writes, driver, config)
    # Recover after a new host starts: no running worker yet.
    await _recover(writes, config)
    with read_transaction(
        writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
    ) as conn:
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.status is ProjectedTurnStatus.COMPLETED
    assert turn.result.session_id == _SESSION
    assert turn.publication_id is not None
    assert await service.read_reply(AGENT, inbox_id) == "Completed before the host crashed reply"
    assert driver.calls == []


async def test_startup_leaves_an_open_turn_unprojected_so_delivery_redelivers_it(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    wake = _Wake()
    writes = _host(home, wake)
    config = _config(home)
    inbox_id = writes.accept(_inbound("Crashed mid-turn")).receipt.inbox_id
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key([inbox_id])
        record_delivery_batch(conn, key, [inbox_id], created_at=_now().isoformat())
    _write_turn(_record_path(config), key, "Crashed mid-turn", closed=False)

    driver = _Driver()
    service = _service(writes, driver, config)
    await _recover(writes, config)
    with read_transaction(
        writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
    ) as conn:
        assert read_projected_turn_for_inbox(conn, inbox_id) is None

    stop = asyncio.Event()
    wake.event.set()
    worker = asyncio.create_task(service.run_inbox(AGENT, wake.event, stop))
    try:
        turn = None
        for _ in range(300):
            with read_transaction(
                writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
            ) as conn:
                turn = read_projected_turn_for_inbox(conn, inbox_id)
            if turn is not None:
                break
            await asyncio.sleep(0.01)
        assert turn is not None
    finally:
        stop.set()
        wake.event.set()
        _ = await asyncio.gather(worker, return_exceptions=True)
    assert driver.calls == [key]
