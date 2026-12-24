from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import (
    MeivaHarnessConfigs,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT


def claude_agent(tmp_path: Path, writes: HostLocalWrites) -> RuntimeHarnesses:
    """The runtime of one Claude Code Agent whose harness is never launched."""
    return _runtime(tmp_path, writes, Harness.CLAUDE_CODE)


def meiva_agent(
    tmp_path: Path, writes: HostLocalWrites, launches: MeivaHarnessConfigs
) -> RuntimeHarnesses:
    """The same for an Agent on the built-in harness, which launches from `launches`."""
    harnesses = _runtime(tmp_path, writes, Harness.MEIVA)
    harnesses.prepare_meiva_harness = launches.prepare
    return harnesses


def _runtime(tmp_path: Path, writes: HostLocalWrites, harness: Harness) -> RuntimeHarnesses:
    clock, built_in = system_clock(), harness is Harness.MEIVA
    executable = tmp_path / "never-launched"
    entry = AgentConfig(
        agent=AGENT,
        workspace=tmp_path,
        activate=True,
        harness=harness,
        meiva_harness=MeivaHarnessProfile(delivery="prefix") if built_in else None,
        model="born" if built_in else None,
    )
    config = HostConfig(
        node=writes.node.local_node,
        cluster=writes.node.cluster_id,
        agents=[entry],
        claude=executable,
        codex=executable,
        meiva_harness_executable=executable,
        port=1,
    )

    def settings(entry: AgentConfig) -> HostHarnessConfig:
        return HostHarnessConfig(
            entry.harness,
            tmp_path,
            {"HOME": str(tmp_path)},
            executable,
            tmp_path,
            meiva_home=tmp_path,
            settings=prompt_settings(),
            model=entry.model,
        )

    def adapter(profiles: dict[UUID, HostHarnessConfig]) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            profiles, writes, clock=clock, input_context=input_context(writes, clock)
        )

    profiles = {} if built_in else {AGENT: settings(entry)}
    store = RuntimeStore(writes, config, {entry.agent: entry})
    store.load()
    return RuntimeHarnesses(
        store,
        adapter(profiles),
        profiles,
        settings,
        lambda changed: adapter(dict(changed)),
        clock,
    )
