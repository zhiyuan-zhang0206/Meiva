"""The Meiva Harness process driver: launch spec, records, steering, stop and recovery."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.context import HostedContext
from base.agents.context.extensions import EMPTY
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.host_capability_wire import BornAncestor
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.host.credentials import NO_CREDENTIALS, HostCredentials
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.external.meiva_harness import (
    MeivaHarnessDriver,
    clean_stale_run_files,
)
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.operator.contracts import (
    QuotaTransition,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NativeConfig,
    NodeConfig,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    compose_handoff,
    prepare_handoff,
    record_handoff,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    extract_native_turn_usage,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.meiva_harness import (
    meiva_harness_configs,
)
from services.agent_runner.agent_host.invocation.host_runtime.tests.host_fixture import (
    fixed_now,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnInterruptedError,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)

_MODEL = "claude-haiku-4-5-20251001"
_FAST = "services.meiva_harness.tests.fake_model:make_model"
_STEERED = "services.meiva_harness.tests.fake_model:make_steered_model"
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


def _node_config(home: Path) -> NodeConfig:
    workspace = home / "workspace"
    workspace.mkdir(exist_ok=True)
    return NodeConfig(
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
                native=NativeConfig(thread_id=42, delivery="prefix"),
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
) -> MeivaHarnessConfig:
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "MEIVA_HOME": str(home),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),  # noqa: S108
    }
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
        executable=sys.executable,
        environ=environment,
        rng=seeded_rng(),
        credentials=values,
        credentials_uid=os.geteuid(),
        timezone="UTC",
        darwin=False,
    )[AGENT]
    return replace(built, llm_override=llm_override)


def _chat(writes: HostLocalWrites, text: str) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("operator:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            "chat",
            text,
        )
    ).receipt.inbox_id


def _turns(
    writes: HostLocalWrites,
    driver: MeivaHarnessDriver,
    *,
    active_handoff: Callable[[UUID], tuple[int | None, bool]] | None = None,
    hosted_context: HostedContext | None = None,
) -> HostTurnExecutor:
    async def execute(turn: HostTurnInput) -> HostTurnResult:
        request = replace(turn, opening_notes=compose_handoff(turn))
        if hosted_context is not None:
            request = replace(request, hosted_context=hosted_context)
        return await driver.run_turn(request)

    return HostTurnExecutor(
        writes,
        execute,
        fixed_now,
        resolve_reply=lambda agent, result: asyncio.to_thread(driver.read_reply, agent, result),
        active_handoff=active_handoff or (lambda _agent: (None, False)),
        consumed_inputs=driver.consumed_inputs,
        prove_completion=driver.prove_completion,
        interrupt=driver.interrupt,
        stopped_work=driver.stopped_work,
    )


async def test_a_missing_model_key_fails_one_turn_naming_the_variable(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, credentials=NO_CREDENTIALS)
    assert (
        config.model_unavailable_reason
        == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
    )
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    turns = _turns(writes, driver)
    inbox_id = _chat(writes, "hello")

    failed = await turns.run_next(AGENT)

    assert failed is not None and failed.inbox_id == inbox_id
    assert (failed.status, failed.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.NOT_SUBMITTED,
    )
    assert failed.failure_detail == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
    assert turns.read(AGENT, inbox_id) == failed
    assert await turns.run_next(AGENT) is None
    assert not config.database.exists()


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
                "MEIVA_CLUSTER_SECRET": "cluster-fixture",
            }
        ),
    )

    assert config.credentials_file == home.resolve() / "credentials"
    assert config.credentials_uid == os.geteuid()
    assert config.model_unavailable_reason is None
    spec = config.launch_spec(host_sdk_socket=None)
    dumped = spec.model_dump_json()
    assert "credentials-key" not in dumped
    assert "gemini-fixture" not in dumped
    ignored = _config(home, credentials=NO_CREDENTIALS)
    assert (
        ignored.model_unavailable_reason
        == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
    )


async def _record_handoff(turns: HostTurnExecutor, writes: HostLocalWrites) -> int:
    transition = QuotaTransition(
        from_harness=Harness.CODEX,
        to_harness=Harness.MEIVA,
        reason="fixture switch",
        decided_at=fixed_now(),
    )
    handoff = await prepare_handoff(
        ProjectionReader(writes, now=fixed_now),
        AGENT,
        transition,
        "A predecessor's letter",
    )
    return record_handoff(writes, handoff)


def _assert_agent_tables_clean(writes: HostLocalWrites) -> None:
    agent_db = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    with read_transaction(agent_db, timeout_s=2) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'"
            ).fetchall()
        }
    assert "native_checkpoints" not in tables
    assert "host_native_admissions" not in tables
    assert "host_native_stops" not in tables


def _assert_checkpoint_content(
    driver: MeivaHarnessDriver, result: HostTurnResult, *, with_handoff: bool
) -> None:
    messages = driver.read_turn_messages(AGENT, result)
    text = "\n".join(str(message.text) for message in messages)
    assert "First Native input" in text
    assert ("A predecessor's letter" in text) == with_handoff


def _assert_consumed_and_proven(
    driver: MeivaHarnessDriver, turns: HostTurnExecutor, completed: HostTurnRecord
) -> None:
    assert completed.result is not None
    stored = turns.read(AGENT, completed.inbox_id)
    assert stored is not None
    operation_id = stored.inbox_operation_id
    assert driver.consumed_inputs(AGENT, None, (operation_id,)) == frozenset({operation_id})
    proven = driver.prove_completion(AGENT, None, operation_id)
    assert proven is not None and proven.harness == "meiva"
    assert proven.reply_ref == completed.result.reply_ref
    assert proven.input_keys == (operation_id,)


def _assert_usage_readable(config: MeivaHarnessConfig, completed: HostTurnRecord) -> None:
    prices = PriceBook(load_archive(), {})
    with read_transaction(config.database, timeout_s=2) as conn:
        rows = extract_native_turn_usage(
            conn,
            completed,
            prices=prices,
            fallback_model=_MODEL,
            fallback_time=fixed_now(),
        )
    assert rows and sum(row.tokens_in for row in rows) > 0


def _assert_sdk_registration(config: MeivaHarnessConfig, sdk: _FakeSDK) -> None:
    assert len(sdk.registered) == 1
    agent, workspace, pid, disabled = sdk.registered[0]
    assert (agent, workspace, disabled) == (AGENT, config.workspace, config.sdk_disable)
    assert pid > 0 and not sdk.active


async def _assert_harness_artifacts(
    writes: HostLocalWrites,
    config: MeivaHarnessConfig,
    driver: MeivaHarnessDriver,
    turns: HostTurnExecutor,
    completed: HostTurnRecord,
    sdk: _FakeSDK,
    *,
    with_handoff: bool,
) -> None:
    assert config.database.is_file()
    _assert_agent_tables_clean(writes)
    assert completed.result is not None
    _assert_checkpoint_content(driver, completed.result, with_handoff=with_handoff)
    _assert_consumed_and_proven(driver, turns, completed)
    _assert_usage_readable(config, completed)
    _assert_sdk_registration(config, sdk)


@pytest.mark.parametrize("with_handoff", [False, True])
async def test_first_turn_owns_a_harness_database_and_settles_its_checkpoint(
    tmp_path: Path, with_handoff: bool
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    sdk = _FakeSDK(home)
    driver = MeivaHarnessDriver(
        lambda _agent: config,
        writes,
        clock=_clock(),
        sdk=sdk,  # pyright: ignore[reportArgumentType]
    )
    handoffs: list[int | None] = [None]

    def active_handoff(_agent: UUID) -> tuple[int | None, bool]:
        return handoffs[0], False

    turns = _turns(writes, driver, active_handoff=active_handoff)
    inbox_id = _chat(writes, "First Native input")
    if with_handoff:
        handoffs[0] = await _record_handoff(turns, writes)

    completed = await turns.run_next(AGENT)

    assert completed is not None and completed.inbox_id == inbox_id
    assert completed.status is HostTurnStatus.COMPLETED and completed.result is not None
    assert completed.result.harness == "meiva"
    assert completed.result.handoff_inbox_id == handoffs[0]
    assert turns.read(AGENT, inbox_id) == completed
    assert await turns.read_reply(AGENT, inbox_id) == "Meiva harness reply"
    await _assert_harness_artifacts(
        writes, config, driver, turns, completed, sdk, with_handoff=with_handoff
    )


async def test_steering_writes_more_inputs_to_the_same_process_and_merges_them(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    gate = home / "steering-gate"
    config = _config(home, llm_override=_STEERED)
    config = replace(
        config, environment={**config.environment, "MEIVA_HARNESS_TEST_GATE": str(gate)}
    )
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    turns = _turns(writes, driver)
    root_id = _chat(writes, "First input")
    wake = asyncio.Event()
    task = asyncio.create_task(turns.run_next(AGENT, wake=wake))
    waiting = home / "steering-gate.waiting"
    try:
        for _ in range(500):
            if waiting.is_file():
                break
            await asyncio.sleep(0.02)
        assert waiting.is_file(), "the first model call never waited on the steering gate"
        steered_id = _chat(writes, "Second input")
        wake.set()
        await asyncio.sleep(0.5)
        _ = gate.touch()
        root = await asyncio.wait_for(task, timeout=15)
    finally:
        _ = task.cancel()
    assert root is not None and root.status is HostTurnStatus.COMPLETED
    assert root.result is not None and root.result.reply_ref is None
    steered = turns.read(AGENT, steered_id)
    assert steered is not None and steered.status is HostTurnStatus.COMPLETED
    assert steered.result is not None and steered.result.reply_ref is not None
    assert await turns.read_reply(AGENT, steered_id) == "Merged reply"
    assert await turns.read_reply(AGENT, root_id) is None
    keys = (root.inbox_operation_id, steered.inbox_operation_id)
    assert driver.consumed_inputs(AGENT, None, keys) == frozenset(keys)


async def test_an_interrupt_frame_stops_the_running_turn(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=_SLOW)
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    turns = _turns(writes, driver)
    inbox_id = _chat(writes, "Stop me")
    task = asyncio.create_task(turns.run_next(AGENT))
    try:
        for _ in range(100):
            if turns.read(AGENT, inbox_id) is not None:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        _ = turns.request_cancel(AGENT, inbox_id)
        stopped = await asyncio.wait_for(task, timeout=15)
    finally:
        _ = task.cancel()
    assert stopped is not None
    assert stopped.status is HostTurnStatus.FAILED
    assert stopped.failure_reason is HostTurnFailure.INTERRUPTED
    assert stopped.cancel_requested
    assert stopped.result is None


async def test_a_hosted_context_with_ancestors_runs_a_real_turn(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    ancestor_workspace = home / "ancestor"
    (ancestor_workspace / "memory").mkdir(parents=True)
    _ = (ancestor_workspace / "memory" / "INHERIT.md").write_text(
        "ancestor inheritance fixture", encoding="utf-8"
    )
    shared_memory = home / "shared-memory"
    standing = HostedContext(
        config.workspace,
        "mini",
        shared_memory,
        lambda: (
            (
                BornAncestor(agent_id=9, label="Parent", machine="mini", depth=1),
                ancestor_workspace,
            ),
        ),
        EMPTY,
    )
    turns = _turns(writes, driver, hosted_context=standing)
    inbox_id = _chat(writes, "Hello with standing context")

    completed = await turns.run_next(AGENT)

    assert completed is not None and completed.inbox_id == inbox_id
    assert completed.status is HostTurnStatus.COMPLETED and completed.result is not None
    assert await turns.read_reply(AGENT, inbox_id) == "Meiva harness reply"
    messages = driver.read_turn_messages(AGENT, completed.result)
    assert any("ancestor inheritance fixture" in str(message.content) for message in messages)
    assert not list((home / "run" / "meiva_harness").glob("*"))


async def test_plain_startup_recovery_proves_a_completed_final_checkpoint(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        request = replace(turn, opening_notes=compose_handoff(turn))
        _ = await driver.run_turn(request)
        raise asyncio.CancelledError

    earlier = HostTurnExecutor(writes, execute, fixed_now)
    inbox_id = _chat(writes, "Completes before the host crashes")
    with pytest.raises(asyncio.CancelledError):
        _ = await earlier.run_next(AGENT)
    recovered = HostTurnExecutor(
        writes,
        execute,
        fixed_now,
        prove_completion=driver.prove_completion,
    )
    settled = recovered.recover_startup(AGENT)
    assert settled is not None and settled.inbox_id == inbox_id
    assert settled.status is HostTurnStatus.COMPLETED and settled.result is not None
    assert settled.result.harness == "meiva"
    assert settled.result.input_keys == (settled.inbox_operation_id,)


async def test_interrupted_final_checkpoint_is_not_a_completion_proof(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=_SLOW)
    driver = MeivaHarnessDriver(lambda _agent: config, writes, clock=_clock())
    inbox_id = _chat(writes, "Interrupted before the host crashes")

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        request = replace(turn, opening_notes=compose_handoff(turn))
        task = asyncio.create_task(driver.run_turn(request))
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
        raise asyncio.CancelledError

    earlier = HostTurnExecutor(writes, execute, fixed_now)
    with pytest.raises(asyncio.CancelledError):
        _ = await earlier.run_next(AGENT)
    stored = earlier.read(AGENT, inbox_id)
    assert stored is not None and stored.status is HostTurnStatus.RUNNING
    assert driver.prove_completion(AGENT, None, stored.inbox_operation_id) is None
    recovered = HostTurnExecutor(
        writes,
        execute,
        fixed_now,
        prove_completion=driver.prove_completion,
    )
    settled = recovered.recover_startup(AGENT)
    assert settled is not None and settled.inbox_id == inbox_id
    assert (settled.status, settled.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.INTERRUPTED,
    )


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
    writes = _host(home)
    config = _config(home)
    pid: list[int] = []

    class _FailingFence:
        def record(self, _agent: UUID, process_pid: int) -> None:
            pid.append(process_pid)
            raise RuntimeError("fence record failed")

        def forget(self, _agent: UUID, _process_pid: int) -> None:
            return None

    driver = MeivaHarnessDriver(
        lambda _agent: config,
        writes,
        clock=_clock(),
        fence=_FailingFence(),  # pyright: ignore[reportArgumentType]
    )
    turns = _turns(writes, driver)
    inbox_id = _chat(writes, "Fence failure")
    failed = await turns.run_next(AGENT)
    assert failed is not None and failed.inbox_id == inbox_id
    assert (failed.status, failed.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.INTERRUPTED,
    )
    assert pid
    assert not list((home / "run" / "meiva_harness").glob("*"))
    assert driver._running == {}
    with pytest.raises(ProcessLookupError):
        os.kill(pid[0], 0)
