import asyncio
import os
import random
import sys
from collections.abc import Callable
from pathlib import Path
from types import CodeType, FrameType
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.config import ConfigBoot
from base.packages.plugins.extensions import ExtensionRegistry
from meiva.sdk_surface.installation import Installation


class GraphAudit:
    def __init__(self) -> None:
        self.imports: list[str] = []
        self.calls: list[tuple[str, str]] = []

    def observe(self, event: str, args: tuple[object, ...]) -> None:
        if (
            event == "import"
            and isinstance(name := args[0], str)
            and name.startswith("agent.graph")
        ):
            self.imports.append(name)
        if (
            event == "exec"
            and isinstance(code := args[0], CodeType)
            and "agent/graph/" in Path(code.co_filename).as_posix()
        ):
            self.imports.append(code.co_filename)

    def profile(self, frame: FrameType, event: str, _arg: object) -> None:
        if event != "call":
            return
        code = frame.f_code
        name, path = code.co_name, code.co_filename
        if (
            "agent/graph/" in path
            or "langgraph/checkpoint/" in path
            or ("langgraph/" in path and name in {"invoke", "ainvoke", "get_state"})
        ):
            self.calls.append((name, path))


async def _drive_wakes(
    config: ConfigBoot,
    home: Path,
    rng: random.Random,
    installation: Installation,
    registry_for: Callable[[Harness], ExtensionRegistry],
    agent_ids: list[int],
    *,
    warm: bool,
    audit: GraphAudit,
) -> None:
    from agent.process_boot import init_process_scope, process_trace_config
    from base.clock import SYSTEM_TIMERS
    from base.cluster.machine.configured import ConfiguredMachineIdentity
    from base.db import Database
    from base.db.code_version_gate import ProcessDbGate
    from base.db.config import db_config_from_boot
    from base.lm.harness.registration import SecureRandom
    from base.telemetry import bind_identity
    from base.telemetry.otlp.trace_readiness import PROCESS_RECORDING
    from services.agent_runner.agent_host.daemon import (
        boot_handles,
        read_parent_facts,
    )
    from services.agent_runner.agent_host.host import AgentHost
    from services.agent_runner.agent_host.lifecycle.configuration import handoff_source, host_policy
    from services.agent_runner.agent_host.lifecycle.native_checkpoints import (
        build_native_checkpoints,
    )

    gate = ProcessDbGate(version=lambda: 1, process="lazy-boot-test", end_process=sys.exit)
    db = Database(db_config_from_boot(config), gate=gate)
    workload, control, bus, _ = boot_handles(db, config, rng, timers=SYSTEM_TIMERS)
    machine = ConfiguredMachineIdentity(config)
    stamping = handoff_source(config)
    init_process_scope(
        machine=machine,
        home=home,
        trace=process_trace_config(config),
        environ=os.environ,
        readiness=PROCESS_RECORDING,
        now=stamping.clock.now,
    )
    bind_identity(process="agent-host-test", home=home, now=stamping.clock.now)
    owner = UUID(int=1)
    factory_calls: list[int] = []

    async def build():
        factory_calls.append(1)
        return await build_native_checkpoints(
            workload,
            registry_for,
            config=config,
            owner=owner,
            machine=machine.name(),
            parent=read_parent_facts(),
            rng=rng,
            clock=system_clock(),
        )

    async with workload, control:
        host = AgentHost(
            pool=workload,
            control_pool=control,
            native_factory=build,
            extensions_for=registry_for,
            machine=machine,
            home=home,
            bus=bus,
            db=db,
            catalog=installation.require_catalog(),
            policy=host_policy(
                config,
                keys=installation.require_provider_keys(),
                rng=SecureRandom(rng),
                pid=os.getpid(),
                user_home=home,
                python=Path(sys.executable),
            ),
            handoff_stamping=stamping,
            runtime_owner=owner,
        )
        try:
            assert factory_calls == []
            if warm:
                checkpoints = await host._get_native_factory()
                assert checkpoints is await host._get_native_factory()
                assert audit.imports
                audit.imports.clear()

            sys.setprofile(audit.profile)
            for agent_id in agent_ids:
                await host.run_turn(agent_id)
            assert host.stats.turns_started == len(agent_ids)
            assert len(factory_calls) == int(warm)
        finally:
            try:
                await host.aclose()
            finally:
                sys.setprofile(None)
        assert audit.calls == [], audit.calls
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT status, runtime_owner, runtime_generation "
            "FROM agents_meta WHERE id = ANY(%s) ORDER BY id",
            (agent_ids,),
        ).fetchall()
        assert rows == [("idling", None, None)] * len(agent_ids), rows
        statuses = conn.execute(
            "SELECT status FROM inbound_messages WHERE agent_id = ANY(%s) ORDER BY agent_id",
            (agent_ids,),
        ).fetchall()
        assert statuses == [("done",)] * len(agent_ids), statuses


async def _external_plugin_modes(
    home: Path, installation: Installation, registry_for: Callable[[Harness], ExtensionRegistry]
) -> None:
    from agent.process_boot import boot_agent_scope
    from base.host.env.agent_slices import ModelOverrides

    for harness in (Harness.CODEX, Harness.CLAUDE_CODE, Harness.ANTIGRAVITY):
        registry = registry_for(harness)
        assert [name for name, _ in registry.preparation_hooks()] == [
            "meiva_memory",
            "meiva_self_evolution",
            "meiva_to_user",
        ]
        assert tuple(registry.state_classes()) == ()
        assert tuple(registry.hooks("before_turn")) == ()
        assert registry is registry_for(harness)
        assert await boot_agent_scope(
            17,
            "unused",
            ModelOverrides.from_pins(None),
            catalog=installation.require_catalog(),
            keys=installation.require_provider_keys(),
            llm_override="",
            home=home,
            harness=harness,
        ) == (None, None)


async def _check(home: Path, warm: bool, agent_ids: list[int], audit: GraphAudit) -> None:
    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from base.agents.context.clients import ClientSet
    from base.clock.tests.seeded_rng import seeded_rng
    from meiva.sdk_surface import process_context
    from meiva.sdk_surface.installation import installed
    from services.agent_runner.agent_host.daemon import (
        read_parent_facts,
    )
    from services.agent_runner.agent_host.lifecycle.configuration import load_host_installation

    def native_state_gate(registry: ExtensionRegistry) -> object:
        from agent.state import plugin_state_schema

        return plugin_state_schema(registry)

    process_context.bind_host_process()
    config = ConfigBoot()
    config.boot()
    rng = seeded_rng()
    installation, registry_for = load_host_installation(
        config,
        clients=ClientSet(),
        rng=rng,
        home=home,
        disabled_entries=(),
        validate_native_state=native_state_gate,
    )
    assert audit.imports == [], audit.imports
    assert "agent.graph" not in sys.modules
    if warm and not agent_ids:
        from services.agent_runner.agent_host.lifecycle.native_checkpoints import (
            build_native_checkpoints,
        )

        pool: AsyncConnectionPool[AsyncConnection] = AsyncConnectionPool(
            "dbname=unused", open=False
        )
        checkpoints = await build_native_checkpoints(
            pool,
            registry_for,
            config=config,
            owner=UUID(int=1),
            machine="local",
            parent=read_parent_facts(),
            rng=rng,
            clock=system_clock(),
        )
        assert checkpoints.graph is not None and checkpoints.saver is not None
        assert len(tuple(registry_for(Harness.MEIVA).hooks("before_turn"))) == 3
        assert audit.imports
        audit.imports.clear()
        await pool.close()
    if agent_ids:
        await _drive_wakes(
            config, home, rng, installation, registry_for, agent_ids, warm=warm, audit=audit
        )
    await _external_plugin_modes(home, installation, registry_for)
    assert installed() is installation
    assert audit.imports == [], audit.imports


if __name__ == "__main__":
    audit = GraphAudit()
    sys.addaudithook(audit.observe)
    asyncio.run(
        _check(Path(sys.argv[1]), sys.argv[2] == "warm", [int(i) for i in sys.argv[3:]], audit)
    )
