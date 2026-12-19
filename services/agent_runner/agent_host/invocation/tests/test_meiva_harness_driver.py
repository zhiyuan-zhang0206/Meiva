"""The Meiva Harness driver on the shared delivery contract: batching, steering, interrupt."""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import sys
from collections.abc import Awaitable, Callable
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.context import HostedContext
from base.agents.context.extensions import EMPTY
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.host_capability_wire import BornAncestor
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.host.credentials import NO_CREDENTIALS, HostCredentials
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from services.agent_runner.agent_host.invocation.external.host_writer_fence import WriterFence
from services.agent_runner.agent_host.invocation.external.meiva_harness import (
    MeivaHarnessDriver,
    clean_stale_run_files,
)
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    QuotaTransition,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    compose_handoff,
    prepare_handoff,
    record_handoff,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_runtime.serve.meiva_harness import (
    meiva_harness_configs,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.startup import (
    recover_startup,
)
from services.agent_runner.agent_host.invocation.host_runtime.tests.host_fixture import (
    fixed_now,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnContractError,
    HostTurnInput,
    HostTurnInterruptedError,
    HostTurnNotSubmittedError,
    HostTurnResult,
    ProjectedTurnFailure,
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.context_window import ContextUsageStore
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_batches,
    record_delivery_batch,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from services.meiva_harness.launch_spec import (
    HarnessLaunchSpec,
    dump_launch_spec,
    load_launch_spec,
)
from services.meiva_harness.record import read_meiva_harness_checkpoint

_MODEL = "claude-haiku-4-5-20251001"
_FAST = "services.meiva_harness.tests.fake_model:make_model"
_STEERED = "services.meiva_harness.tests.fake_model:make_steered_model"
_MULTI = "services.meiva_harness.tests.fake_model:make_multi_model"
_SLOW = "services.meiva_harness.tests.fake_model:make_slow_model"


class _Wake:
    def wake(self, agent: UUID) -> None:
        _ = agent


class _FakeSDK:
    def __init__(self, home: Path) -> None:
        self.path = home / "run" / "host-sdk.sock"
        self.registered: list[tuple[UUID, Path, int, tuple[str, ...]]] = []
        self.active = False

    @contextmanager
    def register_harness_process(
        self, agent: UUID, workspace: Path, pid: int, *, disabled: tuple[str, ...]
    ):
        self.registered.append((agent, workspace, pid, disabled))
        self.active = True
        try:
            yield
        finally:
            self.active = False


def _clock() -> Clock:
    return Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)


def _host(home: Path) -> HostLocalWrites:
    agents = home / "state" / "agents"
    (agents / str(AGENT)).mkdir(parents=True)
    (home / "run").mkdir(exist_ok=True)
    node = HostLocalNode(
        agents,
        home / "state" / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        2,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _origin, target: target == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _node_config(home: Path) -> HostConfig:
    workspace = home / "workspace"
    workspace.mkdir(exist_ok=True)
    return HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[
            AgentConfig(
                agent=AGENT,
                host_node="mini",
                workspace=workspace,
                activate=True,
                harness=Harness.MEIVA,
                model=_MODEL,
                meiva_harness=MeivaHarnessProfile(thread_id=42, delivery="prefix"),
            )
        ],
        port=1,
        local_token_file=home / "not-used",
        credentials_file=Path("credentials"),
    )


def _config(
    home: Path,
    *,
    credentials: HostCredentials | None = None,
    llm_override: str = _FAST,
    gate: Path | None = None,
) -> MeivaHarnessConfig:
    environment = process_environment(
        ProcessKind.MEIVA_HARNESS,
        environ={
            "PATH": os.environ.get("PATH", os.defpath),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),  # noqa: S108
        },
        homes=ProcessHomes(home.resolve(), home.resolve(), home.resolve()),
        launch_facts={"MEIVA_MACHINE_NAME": "mini", "TZ": "UTC"},
    )
    if gate is not None:
        environment["MEIVA_HARNESS_TEST_GATE"] = str(gate)
    values = (
        HostCredentials({"ANTHROPIC_API_KEY": "test-model-key"})
        if credentials is None
        else credentials
    )
    credentials_file = home / "credentials"
    _ = credentials_file.write_text(
        "".join(f"{name}={value}\n" for name, value in sorted(values.secrets.items())),
        encoding="utf-8",
    )
    credentials_file.chmod(0o600)
    built = meiva_harness_configs(
        _node_config(home),
        home=home.resolve(),
        user_home=home.resolve(),
        executable=sys.executable,
        environment=environment,
        rng=seeded_rng(),
        credentials=values,
        credentials_uid=os.geteuid(),
        darwin=False,
    )[AGENT]
    return replace(built, llm_override=llm_override)


def _chat(writes: HostLocalWrites, text: str, delivery: object | None = None) -> int:
    from base.api_contracts.inbox_delivery import InboxDelivery

    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            "chat",
            text,
            delivery=InboxDelivery.STEER if delivery is None else delivery,  # pyright: ignore[reportArgumentType]
        )
    ).receipt.inbox_id


class _Harness:
    def __init__(
        self,
        home: Path,
        config: MeivaHarnessConfig,
        driver: MeivaHarnessDriver,
        writes: HostLocalWrites,
        delivery: DeliveryService,
        wake: asyncio.Event,
        stop: asyncio.Event,
        worker: asyncio.Task[None],
    ) -> None:
        self.home, self.config, self.driver = home, config, driver
        self.writes, self.delivery, self.wake, self.stop, self.worker = (
            writes,
            delivery,
            wake,
            stop,
            worker,
        )

    async def close(self) -> None:
        self.stop.set()
        self.wake.set()
        self.delivery.cancel_for_shutdown()
        self.worker.cancel()
        _ = await asyncio.gather(self.worker, return_exceptions=True)


async def _start(
    tmp_path: Path,
    *,
    credentials: HostCredentials | None = None,
    llm_override: str = _FAST,
    gate: Path | None = None,
    active_handoff: Callable[[UUID], tuple[int | None, bool]] | None = None,
    sdk: _FakeSDK | None = None,
    hosted_context: HostedContext | None = None,
    fence: WriterFence | None = None,
    context_meter: ContextUsageStore | None = None,
    before_offer: Callable[[HarnessTurn], Awaitable[None]] | None = None,
) -> _Harness:
    home = tmp_path.resolve()
    wake = asyncio.Event()
    loop = asyncio.get_running_loop()

    class _QueuedWake:
        def wake(self, agent: UUID) -> None:
            del agent
            _ = loop.call_soon_threadsafe(wake.set)

    writes = replace(_host(home), waker=_QueuedWake())
    config = _config(
        home,
        credentials=credentials,
        llm_override=llm_override,
        gate=gate,
    )
    driver = MeivaHarnessDriver(
        lambda _agent: config,
        writes,
        clock=_clock(),
        sdk=sdk,  # pyright: ignore[reportArgumentType]
        fence=fence,
        context_meter=context_meter,
        before_offer=before_offer,
    )

    def no_handoff(_agent: UUID) -> tuple[int | None, bool]:
        return None, False

    handoff: Callable[[UUID], tuple[int | None, bool]] = (
        active_handoff if active_handoff is not None else no_handoff
    )
    delivery = DeliveryService(
        writes,
        _clock(),
        driver,
        profiles=lambda _agent, harness: RecordProfile(
            harness,  # pyright: ignore[reportArgumentType]
            meiva_database=config.database,
            meiva_thread_id=str(config.thread_id),
            fallback_model=config.model,
        ),
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        active_handoff=handoff,
        opening_notes=lambda turn: tuple(compose_handoff(turn)),
        hosted_context=None if hosted_context is None else lambda _agent: hosted_context,
        prices=PriceBook(load_archive(), {}),
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    return _Harness(home, config, driver, writes, delivery, wake, stop, worker)


def _profiles(config: MeivaHarnessConfig) -> Callable[[UUID, str], RecordProfile]:
    def profile_for(_agent: UUID, harness: str) -> RecordProfile:
        return RecordProfile(
            harness,  # pyright: ignore[reportArgumentType]
            meiva_database=config.database,
            meiva_thread_id=str(config.thread_id),
            fallback_model=config.model,
        )

    return profile_for


def _delivery_service(
    writes: HostLocalWrites, config: MeivaHarnessConfig, driver: MeivaHarnessDriver
) -> DeliveryService:
    return DeliveryService(
        writes,
        _clock(),
        driver,
        profiles=_profiles(config),
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        prices=PriceBook(load_archive(), {}),
    )


async def _recover(
    writes: HostLocalWrites, config: MeivaHarnessConfig, driver: MeivaHarnessDriver
) -> None:
    await recover_startup(
        writes,
        _clock(),
        _profiles(config),
        PriceBook(load_archive(), {}),
        lambda agent, keys: (driver.startup_observations(agent, keys), ()),
        AGENT,
    )


async def _wait_turn(
    writes: HostLocalWrites,
    inbox_id: int,
    *,
    status: ProjectedTurnStatus | None = None,
    timeout: float = 20.0,
):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        with read_transaction(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            turn = read_projected_turn_for_inbox(conn, inbox_id)
        if turn is not None and (status is None or turn.status is status):
            return turn
        await asyncio.sleep(0.02)
    pytest.fail(f"inbox #{inbox_id} was not projected as {status}")


def _checkpoint_text(config: MeivaHarnessConfig) -> str:
    if not config.database.is_file():
        return ""
    try:
        with read_transaction(config.database, timeout_s=1) as conn:
            checkpoint = read_meiva_harness_checkpoint(conn, thread_id="42")
    except (OSError, sqlite3.Error):
        return ""
    if checkpoint is None:
        return ""
    return str(checkpoint.checkpoint["channel_values"].get("messages"))


async def _wait_checkpoint(config: MeivaHarnessConfig, text: str) -> None:
    for _ in range(250):
        if text in _checkpoint_text(config):
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"checkpoint never contained {text!r}")


async def _wait_batch(writes: HostLocalWrites, members: tuple[int, ...]) -> None:
    for _ in range(250):
        with read_transaction(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            if members in read_delivery_batches(conn).values():
                return
        await asyncio.sleep(0.02)
    pytest.fail(f"delivery batch {members} was never recorded")


async def _async_empty() -> str:
    return ""


def test_the_host_built_launch_spec_round_trips_through_the_harness_loader(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    home.mkdir(exist_ok=True)
    config = _config(home)
    socket = home / "run" / "host-sdk.sock"
    spec = config.launch_spec(host_sdk_socket=socket)
    path = home / "spec.json"
    path.write_bytes(dump_launch_spec(spec))
    loaded = load_launch_spec(path)
    assert loaded == spec
    assert loaded.host_sdk_socket == socket
    assert "MEIVA_HOST_SDK_SOCKET" not in loaded.environment
    assert set(spec.model_dump()) == set(HarnessLaunchSpec.model_fields)


async def test_a_malformed_harness_frame_is_a_turn_contract_error(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    home.mkdir(exist_ok=True)
    script = home / "bad-harness"
    script.write_text("#!/bin/sh\nread line\nprintf '%s\\n' 'not-json'\n", encoding="utf-8")
    script.chmod(0o755)
    writes = _host(home)
    config = replace(_config(home), executable=script)
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    inbox_id = _chat(writes, "Hello bad harness")
    caught: list[HostTurnContractError] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        request = HarnessTurn(
            key=turn.inbound.receipt.inbox_operation_id,
            members=(turn.inbound,),
            sender_lookup=turn.sender_lookup,
            opening_notes=compose_handoff(turn),
        )
        try:
            _ = await driver.run_turn(request)
        except HostTurnContractError as error:
            caught.append(error)
            raise HostTurnNotSubmittedError("contract error observed") from error
        raise AssertionError("malformed harness output was accepted")

    executor = HostTurnExecutor(writes, execute, fixed_now)
    record = await executor.run_next(AGENT)
    assert record is not None and record.inbox_id == inbox_id
    assert len(caught) == 1
    detail = str(caught[0])
    assert detail.startswith("Meiva harness emitted an invalid frame:")
    assert len(detail) < 4096


def test_meiva_harness_uses_host_credentials_not_a_home_dotenv(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    home.mkdir(exist_ok=True)
    _ = (home / ".env").write_text("ANTHROPIC_API_KEY=dotenv-key\n", encoding="utf-8")

    config = _config(
        home,
        credentials=HostCredentials(
            {
                "ANTHROPIC_API_KEY": "credentials-key",
                "ANTHROPIC_WORKSPACE_ID": "ws-fixture",
                "ANTHROPIC_CUSTOM_HEADERS": "x-fixture: enabled",
                "GEMINI_API_KEY": "gemini-fixture",
                "BRAVE_API_KEY": "brave-fixture",
            }
        ),
    )

    assert config.credentials_file == home.resolve() / "credentials"
    assert config.credentials_uid == os.geteuid()
    assert config.model_unavailable_reason is None
    dumped = config.launch_spec(host_sdk_socket=None).model_dump_json()
    assert "credentials-key" not in dumped
    assert "gemini-fixture" not in dumped
    ignored = _config(home, credentials=NO_CREDENTIALS)
    assert (
        ignored.model_unavailable_reason
        == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
    )


async def test_a_missing_model_key_fails_one_turn_naming_the_variable(tmp_path: Path) -> None:
    harness = await _start(tmp_path, credentials=NO_CREDENTIALS)
    try:
        assert (
            harness.config.model_unavailable_reason
            == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
        )
        inbox_id = _chat(harness.writes, "hello")
        harness.wake.set()
        turn = await _wait_turn(harness.writes, inbox_id, status=ProjectedTurnStatus.FAILED)
        assert turn.failure_reason is not None and turn.failure_reason.value == "provider_failed"
        assert turn.failure_detail == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
        assert not harness.config.database.exists()
    finally:
        await harness.close()


@pytest.mark.parametrize("with_handoff", [False, True])
async def test_first_turn_owns_a_harness_database_and_settles_its_checkpoint(
    tmp_path: Path, with_handoff: bool
) -> None:
    home = tmp_path.resolve()
    handoffs: list[int | None] = [None]
    sdk = _FakeSDK(home)
    harness = await _start(
        tmp_path,
        sdk=sdk,
        active_handoff=lambda _agent: (handoffs[0], False),
    )
    try:
        if with_handoff:
            transition = QuotaTransition(
                from_harness=Harness.CODEX,
                to_harness=Harness.MEIVA,
                reason="fixture switch",
                decided_at=fixed_now(),
            )
            from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
                ProjectionReader,
            )

            reader = ProjectionReader(
                harness.writes,
                cli_reply=lambda _agent, _result: _async_empty(),
                now=_clock().now,
            )
            handoff = await prepare_handoff(reader, AGENT, transition, "A predecessor's letter")
            handoffs[0] = record_handoff(harness.writes, handoff)
        inbox_id = _chat(harness.writes, "First Meiva Harness input")
        harness.wake.set()
        turn = await _wait_turn(harness.writes, inbox_id)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        assert turn.result.harness == "meiva"
        assert turn.publication_id is not None
        assert await harness.delivery.read_reply(AGENT, inbox_id) == "Meiva harness reply"
        assert harness.config.database.is_file()
        text = _checkpoint_text(harness.config)
        assert "First Meiva Harness input" in text
        assert ("A predecessor's letter" in text) == with_handoff
        with read_transaction(harness.config.database, timeout_s=2) as conn:
            with read_transaction(
                harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
            ) as conn2:
                batches = read_delivery_batches(conn2)
            keys = tuple(batches)
            assert harness.driver.consumed_inputs(AGENT, keys) == frozenset(keys)
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            rows = conn.execute(
                "SELECT COALESCE(SUM(tokens_in), 0) FROM host_llm_usage_ledger"
            ).fetchone()
        assert rows is not None and int(rows[0]) > 0
        assert len(sdk.registered) == 1
        agent, workspace, pid, disabled = sdk.registered[0]
        assert (agent, workspace, disabled) == (
            AGENT,
            harness.config.workspace,
            harness.config.sdk_disable,
        )
        assert pid > 0 and not sdk.active
        del home
    finally:
        await harness.close()


async def test_steering_writes_pending_inputs_as_one_batch_to_the_same_process(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    gate = home / "steering-gate"
    harness = await _start(tmp_path, llm_override=_STEERED, gate=gate)
    try:
        root_id = _chat(harness.writes, "First input")
        harness.wake.set()
        await _wait_checkpoint(harness.config, "First input")
        from base.api_contracts.inbox_delivery import InboxDelivery

        steered_id = _chat(harness.writes, "Second input", InboxDelivery.STEER)
        harness.wake.set()
        await _wait_batch(harness.writes, (steered_id,))
        gate.touch()
        turn = await _wait_turn(harness.writes, steered_id)
        root_turn = await _wait_turn(harness.writes, root_id)
        assert turn.turn_key == root_turn.turn_key
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (root_id, steered_id)
        assert await harness.delivery.read_reply(AGENT, steered_id) == "Merged reply"
        assert await harness.delivery.read_reply(AGENT, root_id) == "Merged reply"
    finally:
        await harness.close()


async def test_queue_then_steer_batches_both_into_the_running_turn(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    gate = home / "queue-steer-gate"
    harness = await _start(tmp_path, llm_override=_STEERED, gate=gate)
    try:
        from base.api_contracts.inbox_delivery import InboxDelivery

        root_id = _chat(harness.writes, "Root input")
        harness.wake.set()
        await _wait_checkpoint(harness.config, "Root input")
        queued = _chat(harness.writes, "Queued input", InboxDelivery.QUEUE)
        harness.wake.set()
        steered = _chat(harness.writes, "Steered input", InboxDelivery.STEER)
        harness.wake.set()
        await _wait_batch(harness.writes, (queued, steered))
        gate.touch()
        turn = await _wait_turn(harness.writes, steered)
        root_turn = await _wait_turn(harness.writes, root_id)
        assert turn.turn_key == root_turn.turn_key
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (
                root_id,
                queued,
                steered,
            )
            batches = read_delivery_batches(conn)
        assert sorted(batches.values()) == [(root_id,), (queued, steered)]
        text = _checkpoint_text(harness.config)
        assert text.index("Queued input") < text.index("Steered input")
    finally:
        await harness.close()


async def test_steer_then_queue_keeps_the_queue_for_the_next_turn(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    gate = home / "steer-queue-gate"
    harness = await _start(tmp_path, llm_override=_MULTI, gate=gate)
    try:
        from base.api_contracts.inbox_delivery import InboxDelivery

        root_id = _chat(harness.writes, "Root input")
        harness.wake.set()
        await _wait_checkpoint(harness.config, "Root input")
        steered = _chat(harness.writes, "Steered input", InboxDelivery.STEER)
        harness.wake.set()
        await _wait_batch(harness.writes, (steered,))
        queued = _chat(harness.writes, "Queued input", InboxDelivery.QUEUE)
        harness.wake.set()
        gate.touch()
        queued_turn = await _wait_turn(harness.writes, queued)
        steered_turn = await _wait_turn(harness.writes, steered)
        root_turn = await _wait_turn(harness.writes, root_id)
        assert steered_turn.turn_key == root_turn.turn_key
        assert queued_turn.turn_key != steered_turn.turn_key
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, steered_turn.turn_key) == (
                root_id,
                steered,
            )
            assert read_projected_turn_inputs(conn, queued_turn.turn_key) == (queued,)
    finally:
        await harness.close()


async def test_two_queued_rows_start_one_next_turn_in_order(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    gate = home / "two-queued-gate"
    harness = await _start(tmp_path, llm_override=_MULTI, gate=gate)
    try:
        from base.api_contracts.inbox_delivery import InboxDelivery

        root_id = _chat(harness.writes, "Root input")
        harness.wake.set()
        await _wait_checkpoint(harness.config, "Root input")
        first = _chat(harness.writes, "First queued", InboxDelivery.QUEUE)
        second = _chat(harness.writes, "Second queued", InboxDelivery.QUEUE)
        harness.wake.set()
        await asyncio.sleep(0.2)
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_delivery_batches(conn).values() == {(root_id,)} or list(
                read_delivery_batches(conn).values()
            ) == [(root_id,)]
        gate.touch()
        second_turn = await _wait_turn(harness.writes, second)
        first_turn = await _wait_turn(harness.writes, first)
        root_turn = await _wait_turn(harness.writes, root_id)
        assert first_turn.turn_key == second_turn.turn_key != root_turn.turn_key
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, second_turn.turn_key) == (first, second)
            assert sorted(read_delivery_batches(conn).values()) == [
                (root_id,),
                (first, second),
            ]
        text = _checkpoint_text(harness.config)
        assert text.index("First queued") < text.index("Second queued")
    finally:
        await harness.close()


async def test_batched_members_each_carry_a_timestamp_header(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    gate = home / "timestamp-gate"
    harness = await _start(tmp_path, llm_override=_MULTI, gate=gate)
    try:
        from base.api_contracts.inbox_delivery import InboxDelivery

        root_id = _chat(harness.writes, "Root input")
        harness.wake.set()
        await _wait_checkpoint(harness.config, "Root input")
        first = _chat(harness.writes, "First queued", InboxDelivery.QUEUE)
        second = _chat(harness.writes, "Second queued", InboxDelivery.QUEUE)
        harness.wake.set()
        gate.touch()
        root_turn = await _wait_turn(harness.writes, root_id)
        first_turn = await _wait_turn(harness.writes, first)
        second_turn = await _wait_turn(harness.writes, second)
        assert root_turn.status is ProjectedTurnStatus.COMPLETED
        assert first_turn.status is ProjectedTurnStatus.COMPLETED
        assert second_turn.status is ProjectedTurnStatus.COMPLETED
        assert first_turn.turn_key == second_turn.turn_key != root_turn.turn_key
        text = _checkpoint_text(harness.config)
        stamp = r"\[\d{4}-\d{2}-\d{2} [A-Z][a-z]{2} \d{2}:\d{2}:\d{2}\]"
        assert re.search(stamp + r"\\n\\nFirst queued", text)
        assert re.search(stamp + r"\\n\\nSecond queued", text)
    finally:
        await harness.close()


async def test_meiva_context_meter_reads_a_non_first_inbox_id(tmp_path: Path) -> None:
    meter = ContextUsageStore()
    harness = await _start(tmp_path, context_meter=meter)
    try:
        first = _chat(harness.writes, "First inbox turn")
        harness.wake.set()
        await _wait_turn(harness.writes, first)
        meter.clear(AGENT)
        second = _chat(harness.writes, "Second inbox turn")
        harness.wake.set()
        await _wait_turn(harness.writes, second)
        reading = meter.get(AGENT)
        assert reading is not None and reading.used_tokens > 0
    finally:
        await harness.close()


@pytest.mark.parametrize("end", ["complete", "cancel"])
async def test_reserved_steer_batch_returns_to_pending_at_turn_end(
    tmp_path: Path, end: str
) -> None:
    reserved = asyncio.Event()
    release = asyncio.Event()

    async def pause(_entry: HarnessTurn) -> None:
        reserved.set()
        await release.wait()

    harness = await _start(tmp_path, llm_override=_STEERED, before_offer=pause)
    try:
        from base.api_contracts.inbox_delivery import InboxDelivery

        root_id = _chat(harness.writes, "Root input")
        harness.wake.set()
        await _wait_checkpoint(harness.config, "Root input")
        steered = _chat(harness.writes, "Reserved steer", InboxDelivery.STEER)
        harness.wake.set()
        await asyncio.wait_for(reserved.wait(), timeout=10)
        await _wait_batch(harness.writes, (steered,))
        if end == "complete":
            root_turn = await _wait_turn(harness.writes, root_id)
            assert root_turn.status is ProjectedTurnStatus.COMPLETED
        else:
            _ = harness.delivery.request_cancel(AGENT, root_id)
            root_turn = await _wait_turn(
                harness.writes, root_id, status=ProjectedTurnStatus.INTERRUPTED
            )
        steered_turn = await _wait_turn(harness.writes, steered)
        assert steered_turn.status is ProjectedTurnStatus.COMPLETED
        assert steered_turn.turn_key != root_turn.turn_key
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, root_turn.turn_key) == (root_id,)
            assert read_projected_turn_inputs(conn, steered_turn.turn_key) == (steered,)
        text = _checkpoint_text(harness.config)
        assert text.index("Root input") < text.index("Reserved steer")
    finally:
        await harness.close()


async def test_steer_while_idle_starts_one_turn(tmp_path: Path) -> None:
    harness = await _start(tmp_path)
    try:
        from base.api_contracts.inbox_delivery import InboxDelivery

        only = _chat(harness.writes, "Idle steer", InboxDelivery.STEER)
        harness.wake.set()
        turn = await _wait_turn(harness.writes, only)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with read_transaction(
            harness.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (only,)
        assert await harness.delivery.read_reply(AGENT, only) == "Meiva harness reply"
    finally:
        await harness.close()


async def test_an_interrupt_frame_stops_the_running_turn(tmp_path: Path) -> None:
    harness = await _start(tmp_path, llm_override=_SLOW)
    try:
        inbox_id = _chat(harness.writes, "Stop me")
        harness.wake.set()
        for _ in range(250):
            if harness.delivery.running_inbox(AGENT) == inbox_id:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        _ = harness.delivery.request_cancel(AGENT, inbox_id)
        turn = await _wait_turn(harness.writes, inbox_id, status=ProjectedTurnStatus.INTERRUPTED)
        assert turn.failure_reason is not None and turn.failure_reason.value == "interrupted"
        assert turn.publication_id is None
    finally:
        await harness.close()


async def test_a_hosted_context_with_ancestors_runs_a_real_turn(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    ancestor_workspace = home / "ancestor"
    (ancestor_workspace / "memory").mkdir(parents=True)
    _ = (ancestor_workspace / "memory" / "INHERIT.md").write_text(
        "ancestor inheritance fixture", encoding="utf-8"
    )
    shared_memory = home / "shared-memory"
    workspace = home / "workspace"
    workspace.mkdir(exist_ok=True)
    standing = HostedContext(
        workspace,
        "mini",
        shared_memory,
        lambda: (
            (
                BornAncestor(agent_id=9, label="Parent", host="mini", depth=1),
                ancestor_workspace,
            ),
        ),
        EMPTY,
    )
    harness = await _start(tmp_path, hosted_context=standing)
    try:
        inbox_id = _chat(harness.writes, "Hello with standing context")
        harness.wake.set()
        completed = await _wait_turn(harness.writes, inbox_id)
        assert completed.status is ProjectedTurnStatus.COMPLETED
        assert await harness.delivery.read_reply(AGENT, inbox_id) == "Meiva harness reply"
        messages = harness.driver.read_turn_messages(AGENT, completed.result, inbox_id)
        assert any("ancestor inheritance fixture" in str(m.content) for m in messages)
        assert not list((home / "run" / "meiva_harness").glob("*"))
    finally:
        await harness.close()


async def test_startup_projects_a_completed_final_checkpoint_and_skips_redelivery(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    inbox_id = _chat(writes, "Completes before the host crashes")
    key = combined_input_key([inbox_id])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(conn, key, [inbox_id], created_at=fixed_now().isoformat())
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, inbox_id)
    assert fact is not None
    _ = await driver.run_turn(
        HarnessTurn(key=key, members=(fact,), sender_lookup=lambda _uuid: (None, None))
    )
    recovered_driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    service = _delivery_service(writes, config, recovered_driver)
    await _recover(writes, config, recovered_driver)
    turn = await _wait_turn(writes, inbox_id, status=ProjectedTurnStatus.COMPLETED)
    assert turn.result.harness == "meiva" and turn.publication_id is not None
    assert await service.read_reply(AGENT, inbox_id) == "Meiva harness reply"
    assert service.running_count == 0


async def test_startup_projects_an_interrupted_final_checkpoint_as_interrupted(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=_SLOW)
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    inbox_id = _chat(writes, "Interrupted before the host crashes")
    key = combined_input_key([inbox_id])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(conn, key, [inbox_id], created_at=fixed_now().isoformat())
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, inbox_id)
    assert fact is not None
    task = asyncio.create_task(
        driver.run_turn(
            HarnessTurn(key=key, members=(fact,), sender_lookup=lambda _uuid: (None, None))
        )
    )
    try:
        for _ in range(200):
            if driver.interrupt(AGENT) and not task.done():
                break
            await asyncio.sleep(0.02)
        with suppress(HostTurnInterruptedError):
            _ = await asyncio.wait_for(task, timeout=15)
    finally:
        if not task.done():
            _ = task.cancel()
    recovered_driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    await _recover(writes, config, recovered_driver)
    turn = await _wait_turn(writes, inbox_id, status=ProjectedTurnStatus.INTERRUPTED)
    assert turn.publication_id is None


def test_runtime_cleanup_removes_stale_spec_and_key_files(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    run_dir = home / "run" / "meiva_harness"
    run_dir.mkdir(parents=True)
    stale = run_dir / "old.json"
    stale_key = run_dir / "old.key"
    leftover_dir = run_dir / "nested"
    leftover_dir.mkdir()
    _ = stale.write_text("{}", encoding="utf-8")
    _ = stale_key.write_text("secret", encoding="utf-8")

    removed = clean_stale_run_files(home)

    assert set(removed) == {stale, stale_key}
    assert not stale.exists() and not stale_key.exists()
    assert leftover_dir.is_dir()


async def test_failure_recording_the_process_cleans_the_spec_and_child(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    pid: list[int] = []

    class _FailingFence:
        def isolate(self, _agent: UUID) -> bool:
            return True

        def record(self, _agent: UUID, process_pid: int) -> None:
            pid.append(process_pid)
            raise RuntimeError("fence record failed")

        def forget(self, _agent: UUID, _process_pid: int) -> None:
            return None

    harness = await _start(tmp_path, fence=_FailingFence())  # pyright: ignore[reportArgumentType]
    try:
        inbox_id = _chat(harness.writes, "Fence failure")
        harness.wake.set()
        failed = await _wait_turn(harness.writes, inbox_id, status=ProjectedTurnStatus.FAILED)
        assert failed.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
        assert failed.failure_detail is not None and "fence record failed" in failed.failure_detail
        assert pid
        assert not list((home / "run" / "meiva_harness").glob("*"))
        assert harness.driver._running == {}
        with pytest.raises(ProcessLookupError):
            os.kill(pid[0], 0)
    finally:
        await harness.close()
