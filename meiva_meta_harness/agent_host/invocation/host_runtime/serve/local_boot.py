import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.paths import repo_root, run_dir
from meiva_meta_harness.agent_host.invocation.external.harness_skills import HarnessSkills
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalBoot,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthState,
    fresh_agent,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    read_local_token,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.agent_numbers import AgentNumbers
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    HostBalanceHandles,
    prepare_host_balances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    InputSettings,
    default_provider_home,
    harness_config,
    initial_known_principals,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import (
    ProvisionedHost,
    ensure_existing_agent_dbs,
    provision,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import (
    QueueWake,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.agent_host.lifecycle.local_token import ensure_local_mcp_token
from meiva_meta_harness.browser_http.bridge.protocol import bridge_hint_key
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal

_log = logging.getLogger(__name__)
_SQLITE_TIMEOUT_S = 5.0
_PEERS = ("agent:", "machine-schedule:")


@dataclass(slots=True)
class ClientInboxSignals:
    hub: EventHub
    loop: asyncio.AbstractEventLoop
    bridged_agents: set[UUID] = field(default_factory=set[UUID])
    cloud_agents: frozenset[UUID] = frozenset()
    cloud_delivery: Callable[[UUID, int], None] | None = None

    def committed(self, agent: UUID, inbox_id: int) -> None:
        if agent in self.bridged_agents:
            _ = self.loop.call_soon_threadsafe(self.hub.nudge, bridge_hint_key(agent))
        if agent in self.cloud_agents and self.cloud_delivery is not None:
            try:
                self.cloud_delivery(agent, inbox_id)
            except (OSError, SQLiteError, ValueError) as exc:
                _log.warning(
                    "Cloud MCP notification unavailable for %s (%s)", agent, type(exc).__name__
                )


@dataclass(frozen=True, slots=True)
class PreparedClients:
    identity: BridgeIdentityStore
    signals: ClientInboxSignals
    status: AttachedRunStatusReader


@dataclass(frozen=True, slots=True)
class PreparedHost:
    process: HostProcess
    managed: ManagedBirthState | None
    provisioned: ProvisionedHost
    numbers: AgentNumbers
    writes: HostLocalWrites
    active: set[UUID]
    inbox: QueueWake
    outbox: QueueWake
    user: OriginPrincipal
    clients: PreparedClients
    runtime: RuntimeStore
    balances: LocalSubscriptionBalances
    balance_db: HostBalanceHandles
    harness_configs: dict[UUID, HostHarnessConfig]
    make_settings: Callable[[AgentConfig], HostHarnessConfig]


def _admit_local_token(identity: BridgeIdentityStore, home: Path) -> None:
    path = ensure_local_mcp_token(home, identity.mint_secret)
    identity.accept_token(read_local_token(path, home=home))


async def prepare_host(
    instance: HeldInstanceLock, process: HostProcess, peer_names: frozenset[str]
) -> PreparedHost:
    """Open the local database and provision local agent owners before transport binding."""
    home = instance.home
    managed = await asyncio.to_thread(
        prepare_managed_birth,
        process.config,
        registry=HostRegistry(home, darwin=process.darwin, now=process.clock.now),
        meiva_home=process.homes.meiva_home,
    )
    if managed is not None:
        process = replace(process, config=managed.config)
    config = process.config
    active: set[UUID] = set()
    loop = asyncio.get_running_loop()
    inbox, outbox = QueueWake(loop), QueueWake(loop)
    mint_secret = process.read_nonce or (lambda: str(fresh_agent(process.clock)))
    mcp_hub = EventHub(
        clock=process.clock.now,
        mint_secret=mint_secret,
        allow_fake_ip_webhooks=config.external_mcp_allow_fake_ip_webhooks,
    )
    user = OriginPrincipal(f"user:{config.cluster}")
    known = initial_known_principals(config, user)

    def admit(principal: OriginPrincipal, agent: UUID) -> bool:
        # Any Agent, external identity or machine schedule of a cluster member may reach an
        # Agent hosted here; the peer route has already checked the cluster token and that the
        # sender is a known cluster host.
        return agent in active and (principal in known or principal.value.startswith(_PEERS))

    known_hosts = peer_names | {config.node}
    boot = HostLocalBoot(
        config.cluster,
        known_hosts,
        _SQLITE_TIMEOUT_S,
        admit,
        inbox,
        lambda _: {},
    )

    signals = ClientInboxSignals(mcp_hub, loop)
    writes = replace(
        boot.open_writer(instance, local_node=config.node, darwin=process.darwin),
        notify_delivery=signals.committed,
    )
    await asyncio.to_thread(ensure_existing_agent_dbs, writes)
    runtime = RuntimeStore(writes, config)
    resume_config = await asyncio.to_thread(runtime.load)
    balance_db = await asyncio.to_thread(
        prepare_host_balances,
        home,
        config.node,
        darwin=process.darwin,
    )
    balances = LocalSubscriptionBalances(
        config.node,
        config.subscription_account_aliases,
        process.clock.now,
        balance_db.local_host_balances,
        balance_db.persist_balance,
        balance_db.discard_prior_accounts,
        antigravity=None if config.antigravity is None else (config.antigravity, process.user_home),
        codex=None if config.codex is None else (config.codex, process.user_home),
        claude=None if config.claude is None else (config.claude, process.user_home),
        probe_log_dir=run_dir(home),
        environ=process.environ,
    )
    numbers = await asyncio.to_thread(
        AgentNumbers.load,
        writes.node.host_db,
        darwin=process.darwin,
        timeout_s=_SQLITE_TIMEOUT_S,
    )
    provisioned, harness_configs, make_settings = await _provision_harnesses(
        process,
        writes,
        numbers,
        runtime,
        resume_config,
        balances,
        home,
    )
    active.update(provisioned.local_agents)
    signals.bridged_agents.update(provisioned.attached_agents)
    signals.cloud_agents = provisioned.record_free_agents
    identity = BridgeIdentityStore(
        await asyncio.to_thread(ensure_host_db, home / "state", darwin=process.darwin),
        process.darwin,
        mint_secret,
        writes.node.commit_gate,
    )
    await asyncio.to_thread(_admit_local_token, identity, home)
    clients = PreparedClients(
        identity, signals, AttachedRunStatusReader(writes, identity.active_binding)
    )

    return PreparedHost(
        process,
        managed,
        provisioned,
        numbers,
        writes,
        active,
        inbox,
        outbox,
        user,
        clients,
        runtime,
        balances,
        balance_db,
        harness_configs,
        make_settings,
    )


async def _provision_harnesses(
    process: HostProcess,
    writes: HostLocalWrites,
    numbers: AgentNumbers,
    runtime: RuntimeStore,
    resume_config: HostConfig,
    balances: LocalSubscriptionBalances,
    home: Path,
) -> tuple[
    ProvisionedHost, dict[UUID, HostHarnessConfig], Callable[[AgentConfig], HostHarnessConfig]
]:
    config = process.config
    skills = await asyncio.to_thread(HarnessSkills.load, repo_root())
    await asyncio.to_thread(
        skills.prepare_all,
        partial(default_provider_home, user_home=process.user_home),
    )
    make_settings = partial(
        harness_config,
        config,
        home,
        environ=process.environ,
        user_home=process.user_home,
        meiva_home=process.homes.meiva_home,
        balances=balances,
        prepare_home=skills.prepare,
        input_settings=InputSettings(
            config.meiva_harness_executable,
            process.schedules.environ,
            home,
            None if config.credentials_file is None else home / config.credentials_file,
            None if config.credentials_file is None else process.euid,
        )
        if config.meiva_harness_executable is not None
        else None,
    )
    harness_configs: dict[UUID, HostHarnessConfig] = {}

    def prepare_agent(entry: AgentConfig) -> None:
        pin = runtime.pin(entry.agent)
        effective = runtime.effective(entry.agent, pin)
        if effective.meiva_harness is None:
            harness_configs[entry.agent] = make_settings(effective)
        elif not process.meiva_harness.prepare(effective):
            raise ValueError("Meiva Harness has no launch configuration for this Agent")

    provisioned = await asyncio.to_thread(
        provision,
        writes,
        resume_config,
        numbers=numbers,
        home=home,
        user_home=process.user_home,
        prepare_agent=prepare_agent,
    )
    return provisioned, harness_configs, make_settings
