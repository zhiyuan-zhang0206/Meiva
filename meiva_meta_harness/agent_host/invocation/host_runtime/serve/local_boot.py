import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import UUID

from base.paths import repo_root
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
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    HostBalanceHandles,
    prepare_host_balances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_inbox import (
    AttachedInbox,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AgyProviderStatus,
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
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal

_log = logging.getLogger(__name__)
_SQLITE_TIMEOUT_S = 5.0
_PEERS = ("agent:", "machine-schedule:")


@dataclass(frozen=True, slots=True)
class PreparedHost:
    process: HostProcess
    managed: ManagedBirthState | None
    provisioned: ProvisionedHost
    writes: HostLocalWrites
    active: set[UUID]
    attached: set[UUID]
    inbox: QueueWake
    outbox: QueueWake
    user: OriginPrincipal
    attached_inbox: AttachedInbox
    attached_status: AttachedRunStatusReader
    runtime: RuntimeStore
    balances: LocalSubscriptionBalances
    balance_db: HostBalanceHandles
    harness_configs: dict[UUID, HostHarnessConfig]
    make_settings: Callable[[AgentConfig], HostHarnessConfig]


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
    attached: set[UUID] = set()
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

    def hint_client(agent: UUID) -> None:
        attached_inbox.hint(agent, loop)

    def notify_delivery(agent: UUID, inbox_id: int) -> None:
        attached_inbox.notify_delivery(agent, inbox_id)

    writes = replace(
        boot.open_writer(instance, local_node=config.node, darwin=process.darwin),
        hint_client=hint_client,
        notify_delivery=notify_delivery,
    )
    attached_status = _attached_run_status(process, writes)
    attached_inbox = AttachedInbox(writes, attached, mcp_hub, attached_status)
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
        claude=config.claude,
        environ=process.environ,
    )
    provisioned, harness_configs, make_settings = await _provision_harnesses(
        process,
        writes,
        runtime,
        resume_config,
        balances,
        home,
    )
    active.update(provisioned.local_agents)
    attached.update(provisioned.attached_agents)

    return PreparedHost(
        process,
        managed,
        provisioned,
        writes,
        active,
        attached,
        inbox,
        outbox,
        user,
        attached_inbox,
        attached_status,
        runtime,
        balances,
        balance_db,
        harness_configs,
        make_settings,
    )


def _prepare_meiva_harness_fallback(
    process: HostProcess, runtime: RuntimeStore, agent: UUID
) -> None:
    fallback = process.meiva_harness_fallbacks
    try:
        ready = fallback is not None and fallback.prepare(
            runtime.effective(agent, runtime.pin(agent))
        )
    except (OSError, ValueError):
        ready = False
    if not ready:
        _log.warning("Configured Meiva fallback is unavailable for agent %s", agent)


async def _provision_harnesses(
    process: HostProcess,
    writes: HostLocalWrites,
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
        parent_environ=process.parent_environ,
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
        elif pin is not None:
            _prepare_meiva_harness_fallback(process, runtime, entry.agent)

    provisioned = await asyncio.to_thread(
        provision,
        writes,
        resume_config,
        home=home,
        user_home=process.user_home,
        prepare_agent=prepare_agent,
    )
    return provisioned, harness_configs, make_settings


def _attached_run_status(process: HostProcess, writes: HostLocalWrites) -> AttachedRunStatusReader:
    return AttachedRunStatusReader(
        writes,
        AgyProviderStatus(home_dir=process.user_home, environ=process.environ),
    )
