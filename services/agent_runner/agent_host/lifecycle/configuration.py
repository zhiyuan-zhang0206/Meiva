# meiva:note
# The host root supplies its configuration authority and producer without eagerly constructing a complete Settings view for a profile-restricted process.
# meiva:link services/agent_runner/agent_host/lifecycle/docs/configuration.md

import random
from collections.abc import Callable
from dataclasses import replace
from functools import cache, partial
from pathlib import Path

from base.agents.birth.harness_credentials import subscription_credentials
from base.agents.context.clients import ClientSet
from base.agents.messages.timestamp_policy import TimestampSource
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot, settings
from base.db.usage_ledger import bind_usage_ledger
from base.host.boundary.untyped import object_of
from base.host.env.registry import child_env
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.harness.registration import SecureRandom
from base.lm.harness.wiring import HarnessOtlp
from base.native_process.loaded_commit import LoadedCommit
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S
from base.packages.plugins.extensions import ExtensionRegistry
from base.packages.plugins.load_report import reporter
from base.packages.plugins.loading import ExternalPreparationUnavailableError, FaceMode, StateGate
from base.packages.plugins.loading.faces import import_faces
from base.telemetry.process_logging import init_gateway_process
from meiva.sdk_surface.extensions import load_extensions
from meiva.sdk_surface.installation import Installation
from services.agent_runner.agent_host.pools import PoolBounds
from services.agent_runner.agent_host.runtime import (
    HarnessOomPolicy,
    HostCachePolicy,
    HostPolicy,
    PersonalDreamPolicy,
    StallTiming,
    WorkspaceHygienePolicy,
)

__all__ = [
    "boot_process",
    "handoff_source",
    "host_policy",
    "initialize_logging",
    "load_host_installation",
    "load_installation",
    "pool_bounds",
]


# meiva:note
# The entry resolves the home it runs under; this module boots the configuration and returns it.
def boot_process() -> ConfigBoot:
    config = ConfigBoot()
    config.boot()
    config.ensure_eager()
    return config


def _view_field(view: object, domain: str, field: str) -> object:
    return object_of(getattr, object_of(getattr, view, domain), field)


def host_policy(
    config: ConfigBoot,
    *,
    keys: ProviderKeys,
    rng: SecureRandom,
    pid: int,
    user_home: Path,
    python: Path,
) -> HostPolicy:
    daemon = config.view.daemon
    observability = config.view.observability
    return HostPolicy(
        user_delivery_mode=config.view.agent.user_delivery_mode,
        harness_oom=HarnessOomPolicy(
            visible_score_adj=config.view.agent.harness_oom_score_adj,
            hidden_score_adj=config.view.agent.harness_hidden_oom_score_adj,
        ),
        harness_otlp=(
            HarnessOtlp(
                f"http://127.0.0.1:{observability.harness_otlp_port}/meiva-harness",
                traces=observability.trace_enabled,
            )
            if observability.telemetry_otlp_enabled
            else None
        ),
        max_concurrent_turns=daemon.host_max_concurrent_turns,
        provider_keys=keys,
        harness_environ={
            **child_env(config.process_environment()),
            **subscription_credentials(config.process_environment()),
        },
        environ=config.process_environment(),
        rng=rng,
        pid=pid,
        user_home=user_home,
        python=python,
        cache=HostCachePolicy(
            idle_ttl_seconds=daemon.host_agent_idle_ttl_seconds,
            external_harness_idle_ttl_seconds=daemon.host_external_harness_idle_ttl_seconds,
            size=daemon.host_agent_cache_size,
        ),
        llm_override=config.view.lm.llm_override,
        default_reader=lambda domain, field: _view_field(config.view, domain, field),
        clock_factory=lambda: Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS),
        harness_registration_ttl_seconds=daemon.harness_registration_ttl_seconds,
        harness_switch_stage_timeout_seconds=daemon.host_harness_switch_stage_timeout_seconds,
        stall=StallTiming(
            scan_interval_s=daemon.host_turn_progress_scan_interval_seconds,
            no_progress_timeout_s=daemon.host_turn_no_progress_timeout_seconds,
            unwind_timeout_s=CANCEL_UNWIND_TIMEOUT_S,
        ),
        workspace_hygiene=WorkspaceHygienePolicy(
            enabled=daemon.workspace_hygiene_enabled,
            max_items_per_dir=daemon.workspace_hygiene_max_items_per_dir,
            remind_cooldown_seconds=daemon.workspace_hygiene_remind_cooldown_seconds,
        ),
        personal_dream=PersonalDreamPolicy(
            enabled=daemon.personal_dream_enabled,
            cooldown_seconds=daemon.personal_dream_cooldown_seconds,
            index_max_lines=daemon.personal_dream_index_max_lines,
            max_files=daemon.personal_dream_max_files,
        ),
    )


# meiva:note
# The process root keeps stamping as an independent resource, outside the host's policy values.
def handoff_source(config: ConfigBoot) -> TimestampSource:
    return TimestampSource(
        clock=Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS),
        timestamps_enabled=config.view.general.message_timestamps,
    )


def pool_bounds(config: ConfigBoot) -> PoolBounds:
    return PoolBounds(
        workload_max_size=config.view.daemon.host_db_pool_max_size,
        control_max_size=config.view.daemon.host_control_pool_max_size,
        acquire_timeout_s=config.view.agent.db_pool_acquire_timeout_seconds,
        slow_acquire_warn_s=config.view.agent.db_pool_slow_acquire_warn_seconds,
    )


def load_installation(
    config: ConfigBoot,
    *,
    clients: ClientSet,
    load_extensions: Callable[..., object],
    rng: random.Random,
    home: Path,
    disabled_entries: tuple[str, ...],
) -> Installation:
    from base.agents.sdk.call_policy import process_sampling_owner
    from base.config.service_read import ConfigAuthority
    from base.lm.factory import process_provider_keys
    from base.packages.plugin_providers import build_model_catalog
    from meiva.sdk_surface.installation import installed

    env_path = home / ".env"
    if config.view.profile is None:
        authority = ConfigAuthority(runtime=config.view, all_domains=config.view, env_path=env_path)
    else:
        authority = ConfigAuthority.deferred(
            runtime=config.view, build_all_domains=config.complete_read_model, env_path=env_path
        )
    catalog = replace(
        build_model_catalog(home=home),
        usage_ledger=partial(
            bind_usage_ledger,
            clients.database,
            ConfiguredMachineIdentity(config).name,
            home,
            connect=clients.usage_ledger_connection,
        ),
    )
    load_extensions(
        home=home,
        catalog=catalog,
        provider_keys=process_provider_keys(catalog, environ=config.process_environment()),
        authority=authority,
        sampling=process_sampling_owner(rng, environ=config.process_environment()),
        clients=clients,
        clock=Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS),
        disabled_entries=disabled_entries,
    )
    installation = installed()
    if installation is None:
        raise RuntimeError("the plugin load did not install its SDK surface")
    return installation


def _runtime_extensions(
    home: Path, rejected_surfaces: set[str], *, validate_native_state: StateGate
) -> Callable[[Harness], ExtensionRegistry]:
    @cache
    def registry(mode: FaceMode) -> ExtensionRegistry:
        validate_state = validate_native_state if mode is FaceMode.NATIVE else None
        loaded = import_faces(mode=mode, home=home, validate_state=validate_state)
        rejected = tuple(name for name, _ in loaded.registry.plugins if name in rejected_surfaces)
        if rejected and mode is FaceMode.EXTERNAL:
            raise ExternalPreparationUnavailableError(
                f"SDK surface refused enabled External plugin(s): {', '.join(rejected)}"
            )
        return ExtensionRegistry(
            tuple(entry for entry in loaded.registry.plugins if entry[0] not in rejected_surfaces)
        )

    def for_harness(harness: Harness) -> ExtensionRegistry:
        return registry(FaceMode.NATIVE if harness is Harness.MEIVA else FaceMode.EXTERNAL)

    return for_harness


def load_host_installation(
    config: ConfigBoot,
    *,
    clients: ClientSet,
    rng: random.Random,
    home: Path,
    disabled_entries: tuple[str, ...],
    validate_native_state: StateGate,
) -> tuple[Installation, Callable[[Harness], ExtensionRegistry]]:
    rejected: set[str] = set()
    log_failure = reporter(None)

    def record_failure(plugin: str, error: BaseException) -> None:
        rejected.add(plugin)
        log_failure(plugin, error)

    installation = load_installation(
        config,
        clients=clients,
        load_extensions=partial(
            load_extensions,
            mode=FaceMode.SURFACE,
            guard_surface=True,
            report=record_failure,
        ),
        rng=rng,
        home=home,
        disabled_entries=disabled_entries,
    )
    return installation, _runtime_extensions(
        home, rejected, validate_native_state=validate_native_state
    )


def initialize_logging(
    clients: ClientSet, machine: MachineIdentityReader, image: LoadedCommit, home: Path
) -> None:
    try:
        init_gateway_process(
            name="agent_host",
            producer=clients.event_pipeline,
            machine_reader=machine.name,
            image=image,
            home=home,
        )
    except BaseException as primary:
        try:
            clients.close()
        except BaseException as secondary:
            primary.add_note(f"Host logging cleanup also failed: {secondary!r}")
        raise


# meiva:note
# The smallest exec footprint the memory guard kills for, in bytes.
#
# Configuration, read here in the process bootstrap and handed to the guard: a guard that
# read settings itself could not be tested with a floor and would answer differently on
# another machine.
def relief_floor_bytes() -> int:
    return settings.agent.exec_memory_guard_floor_mb * 1024 * 1024
