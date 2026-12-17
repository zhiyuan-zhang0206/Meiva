# meiva:note
# The SDK entry completes its own namespace imports before allowing the lazy SDK installation.
# A bare non-agent import leaves context unbound and does not import database, Redis,
# HTTP or model connection stacks. The SDK boot builds no database or Redis client: the
# process clients it assembles carry only a database factory a root hands over. Process
# clients retain their supplied configuration and build connections only on first use;
# installation clients outlive an attachment, while bound calls retain the attachment's
# own clients. A reload must preserve the first-loaded code image and process-context
# slots instead of relabeling or clearing already-running code.
#
# Booting an external process is `meiva/boot_external.py`: the same work whoever borrowed the
# identity, next to the SDK process bootstrap it builds on.
# meiva:link meiva/docs/boot-contracts.md

from __future__ import annotations

import atexit
import os
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import assert_never

from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.identity import AgentIdentity
from base.agents.messages.external_caller import external_caller
from base.agents.sdk import call_policy
from base.agents.sdk.call_policy import SamplingPolicyOwner
from base.api_contracts.agent_contract import Harness
from base.api_contracts.caller_identity import CallerIdentity
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.configuration import clock_config_from_boot
from base.clock.system_zone import system_timezone, zone_name
from base.cluster.machine import MachineFacts, MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.config.service_read import ConfigAuthority
from base.host.boundary.untyped import object_mapping
from base.host.env.agent_env import AGENT_ID_ENV
from base.host.env.agent_slices import LaunchedFields
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.log import guard_default_logging
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.telemetry.delivery.pipeline import EventPipeline
from base.telemetry.delivery.state import SDK_PROCESS
from meiva.mcps import McpClients
from meiva.mcps.config import MCP_CONNECT_TIMEOUT_SECONDS
from meiva.sdk_surface import meiva_module, process_context
from meiva.sdk_surface.installation import NO_SURFACE, SdkSurface
from meiva.sdk_surface.process_context import ContextOutsideProcessError
from meiva.sdk_surface.pure.plans.load_plan import (
    IdentityFacts,
    LaunchFacts,
    LoadFacts,
    LoadStep,
    MissingNameFacts,
    MissingNameStep,
    launched_process,
    plan_load,
    plan_missing_name,
)


# meiva:note
# A process without a service lifespan closes sampling at interpreter exit.
# `uninstall` unregisters that callback.
def process_sampling_owner(
    rng: random.Random, *, environ: Mapping[str, str]
) -> SamplingPolicyOwner:
    owner = call_policy.process_sampling_owner(rng, environ=environ)
    atexit.register(owner.close)
    return owner


# meiva:note
# What the clients of one SDK process read, each on its first use: the clock its event pipeline
# stamps with, the OTLP posture of that pipeline and the MCP request timeout. A process the host
# launched exports to this machine's collector and waits the module's request timeout
# (`launched`); nothing is read at construction, so a root builds its clients before anything has
# to be readable.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
@dataclass(frozen=True, slots=True)
class ClientInputs:
    now: Callable[[], datetime]
    otlp_enabled: Callable[[], bool]
    otlp_endpoint: Callable[[], str]
    mcp_connect_timeout_seconds: Callable[[], float]

    @classmethod
    def launched(cls, clock: Clock) -> ClientInputs:
        from base.telemetry.host_telemetry import DEFAULT_OTEL_ENDPOINT

        return cls.exporting_to(clock, DEFAULT_OTEL_ENDPOINT)

    # meiva:note
    # A launched process whose launcher named the collector: `None` is the launcher saying export
    # is off, so the pipeline sends nothing.
    @classmethod
    def exporting_to(cls, clock: Clock, otlp_endpoint: str | None) -> ClientInputs:
        return cls(
            now=clock.now,
            otlp_enabled=lambda: otlp_endpoint is not None,
            otlp_endpoint=lambda: otlp_endpoint or "",
            mcp_connect_timeout_seconds=lambda: MCP_CONNECT_TIMEOUT_SECONDS,
        )

    # meiva:note
    # The same readers over a `ConfigBoot` a root that still owns one hands in (the exec child and
    # the installation's settings surface); its overlays win over the raw environment.
    @classmethod
    def from_boot(cls, config: ConfigBoot) -> ClientInputs:
        return cls(
            now=lambda: Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS).now(),
            otlp_enabled=lambda: config.view.observability.telemetry_otlp_enabled,
            otlp_endpoint=lambda: config.view.observability.telemetry_otlp_endpoint,
            mcp_connect_timeout_seconds=lambda: config.view.sandbox.mcp_connect_timeout_seconds,
        )


# meiva:note
# The wall clock of a launched process: UTC instants, formatted for people in the system timezone
# (`TZ` in `environment` when the launcher set one, else the operating system's zone).
def launched_clock(environment: Mapping[str, str]) -> Clock:
    utc = Clock(ClockConfig("UTC", None, message_timestamp_weekday=False), timers=SYSTEM_TIMERS)
    local = utc.now().astimezone().tzinfo or UTC
    name = zone_name(system_timezone(environment, local_zone=local))
    return Clock(ClockConfig(name, name, message_timestamp_weekday=False), timers=SYSTEM_TIMERS)


# meiva:note
# The machine a launched process acts on: the node name its launcher states in the launch
# environment (`MEIVA_MACHINE_NAME`). A launched process serves no machine role of its own. A
# launch without the name raises at the first read of it, not at construction.
def launched_machine(environment: Mapping[str, str]) -> MachineFacts:
    return MachineFacts.of(name=environment.get("MEIVA_MACHINE_NAME", ""), role=())


# meiva:note
# The clients one SDK process owner builds from its inputs. Nothing connects at construction: the
# event pipeline and the MCP client set build on first use, reading `inputs` then. The root names
# the owners the clients share: the `machine` identity it also gives its logger and event pipeline,
# the `home` and the generator. The SDK builds no database or Redis client of its own.
def process_clients(
    *,
    inputs: ClientInputs,
    machine: MachineIdentityReader,
    home: Path | None = None,
    rng: random.SystemRandom | None = None,
) -> ClientSet:
    def pipeline() -> EventPipeline:
        from base.paths.home import resolve_meiva_home
        from base.telemetry import build_pipeline

        return build_pipeline(
            machine=machine,
            home=home if home is not None else resolve_meiva_home(),
            now=inputs.now,
            otlp_enabled=inputs.otlp_enabled,
            otlp_endpoint=inputs.otlp_endpoint,
            rng=rng if rng is not None else _new_rng(),
        )

    # meiva:note
    # The MCP client set reads its request timeout once, when the first MCP call builds it.
    def mcp_clients() -> McpClients:
        from base.paths.home import resolve_meiva_home

        return McpClients.for_home(
            home if home is not None else resolve_meiva_home(),
            inputs.mcp_connect_timeout_seconds(),
            timers=SYSTEM_TIMERS,
            environ=os.environ,
        )

    return ClientSet(pipeline_factory=pipeline, factories={McpClients: mcp_clients})


# meiva:note
# The clients of a root that holds a `ConfigBoot` and its machine identity.
def derived_clients(config: ConfigBoot, machine: MachineIdentityReader) -> ClientSet:
    return process_clients(inputs=ClientInputs.from_boot(config), machine=machine)


def context_from_description(
    description: Mapping[str, object],
    *,
    config: ConfigBoot,
    original_incarnation: RuntimeIncarnation | None = None,
) -> MeivaContext:
    machine = ConfiguredMachineIdentity(config)
    return MeivaContext.from_description(
        description,
        environ=config.process_environment(),
        clients=derived_clients(config, machine),
        machine=machine,
        original_incarnation=original_incarnation,
    )


def launch_agent_id(env: Mapping[str, str]) -> int | None:
    raw = env.get(AGENT_ID_ENV)
    return None if raw is None else int(raw)


# meiva:note
# The context of a process the host launched, built from its launch environment `env` alone: its
# identity, harness and machine read that mapping, and its clock is the system clock it names.
def launched_context(*, env: Mapping[str, str]) -> MeivaContext | None:
    guard_default_logging()
    agent_id = launch_agent_id(env)
    schedule_id = env.get("MEIVA_SCHEDULE_ID")
    if agent_id is None and schedule_id is None:
        return None
    from base.paths.home import resolve_meiva_home

    # The configuration this process was launched with: later writes to the live environment
    # (which `environ` still carries for the processes this one starts) do not reconfigure it.
    launch = dict(env)
    machine = launched_machine(launch)
    clock = launched_clock(launch)
    raw_harness = env.get("MEIVA_HARNESS", "").strip()
    harness = Harness(raw_harness) if raw_harness in set(Harness) else Harness.MEIVA
    rng = _new_rng()
    return MeivaContext(
        identity=AgentIdentity(
            agent_id=agent_id,
            owns_loop=False,
            actor=None if schedule_id is None else f"schedule:{int(schedule_id)}",
        ),
        harness=harness,
        clients=process_clients(inputs=ClientInputs.launched(clock), machine=machine),
        machine=machine,
        clock_factory=lambda: clock,
        user_home=Path.home(),
        meiva_home=resolve_meiva_home(),
        environ=env,
        rng=rng,
    )


def _door_import_complete() -> bool:
    return bool(object_mapping(meiva_module().__dict__).get("_init_complete", False))


def _identity_facts(context: MeivaContext | None) -> IdentityFacts | None:
    identity = None if context is None else context.identity
    if identity is None:
        return None
    return IdentityFacts(
        has_agent_id=identity.agent_id is not None,
        owns_loop=bool(identity.owns_loop),
        has_actor=identity.actor is not None,
    )


def _launch_facts(context: MeivaContext | None, env: Mapping[str, str]) -> LaunchFacts:
    return LaunchFacts(
        host=process_context.is_host_process(),
        context_bound=context is not None,
        identity=_identity_facts(context),
        env_has_agent_id=AGENT_ID_ENV in env,
        env_has_schedule_id="MEIVA_SCHEDULE_ID" in env,
    )


@dataclass(frozen=True, slots=True)
class _SlotFacts:
    installed: bool
    attempted: bool
    failed: bool


def _slot_facts() -> _SlotFacts:
    from meiva.sdk_surface.installation import Loading, installed, slot

    current = installed()
    holder = slot()
    return _SlotFacts(
        installed=current is not None,
        attempted=isinstance(holder, Loading),
        failed=isinstance(holder, Loading) and holder.failure is not None,
    )


# meiva:note
# The clock an SDK process states before it has resolved any configuration: the callable resolves
# the settings clock the first time an event is actually stamped, so binding the identity reads no
# settings. Importing `meiva` and sharing a boot must stay cold — a test makes `MEIVA_TIMEZONE`
# invalid and requires the import to succeed — and a process that never stamps anything never pays
# for the read.
def deferred_clock_now() -> datetime:
    return Clock.from_settings().now()


def _env_machine_name() -> str:
    from base.cluster.machine import MachineNameMissing

    raw = os.environ.get("MEIVA_MACHINE_NAME", "").strip()
    if not raw:
        raise MachineNameMissing("MEIVA_MACHINE_NAME is not set in the process environment")
    return raw


# meiva:note
# The label a process gets when the SDK is what brought it here: `process_name()` documents
# `sdk` as "a process that used the SDK without running a boot seam". Bound on plugin load, not
# on `import meiva` — an import that never asks for a namespace has not started working.
def bind_sdk_identity(home: Path) -> bool:
    from base import telemetry
    from base.native_process.loaded_commit import LoadedCommit

    # meiva:note
    # The process clock this binding establishes: `deferred_clock_now` states how to read it
    # without reading it, and the load rebinds the clock it builds from its own configuration once
    # it has one. An event whose producer passed no `ts` is stamped with that clock rather than
    # with a second time source read behind the caller's back.
    return telemetry.bind_identity_if_unbound(
        process=SDK_PROCESS,
        home=home,
        now=deferred_clock_now,
        deployed_sha=LoadedCommit.capture().sha,
        machine_reader=_env_machine_name,
    )


# meiva:note
# Idempotently install the SDK surface of this process; the facade `meiva.ensure_sdk_surface_installed`
# forwards here. This is the place that reads the process: the installation slot, the bound
# context and the launch environment become `LoadFacts`, `plan_load` chooses the step, and only a
# plan that loads a surface resolves the owners it needs (`LoadInputs`) before `load_surface`
# installs them. Every other step is settled by `settle_installed` from the step and the context
# alone. `sdk` is what the process root adds to the framework surface (the exec child names the
# wraps and skill roots of its own built-in features). A `clients` set the caller supplies is the one the installation meters through; none
# supplied means the installation builds its own cold set and closes it at interpreter exit,
# so an attachment's shorter-lived clients are never borrowed.
def ensure_sdk_surface_installed(
    *,
    config: ConfigBoot | None = None,
    launched: LaunchedFields | None = None,
    machine: MachineIdentityReader | None = None,
    context: MeivaContext | None = None,
    clients: ClientSet | None = None,
    sdk: SdkSurface = NO_SURFACE,
) -> None:
    from base import paths
    from meiva.sdk_surface import install as _sdk_install

    guard_default_logging()
    if context is not None:
        process_context.bind_context(context)
    else:
        context = process_context.bound_context()
    env = os.environ
    external = context is not None and context.harness is not Harness.MEIVA
    home = paths.meiva_home()
    # meiva:note
    # A process that uses the SDK without a boot seam — an operator's ad-hoc script, a one-shot
    # that calls `meiva.memory` before any logger binds — used to write its audit rows as
    # `machine='unknown', process='unknown'`, which answers nothing (task #6347). Loading the
    # plugin surface is exactly the moment such a process begins acting as an SDK client, and this
    # is the composition root that already resolves the home. It never renames a process that
    # bound its own identity, and a later `init_telemetry` replaces the `sdk` label.
    named_here = bind_sdk_identity(home)
    state = _slot_facts()
    plan = plan_load(
        LoadFacts(
            installed=state.installed,
            attempted=state.attempted,
            failed=state.failed,
            config_supplied=config is not None or launched is not None,
            context_bound=context is not None,
            launched=launched_process(_launch_facts(context, env)),
        )
    )
    if plan.step is not LoadStep.LOAD_SURFACE:
        settle_installed(plan.step, context)
        return
    if plan.prepare_launched:
        context = _prepare_launched_context(env)
    disabled = process_disable_entries()
    _apply_disable(disabled)
    _sdk_install.mark_load_attempt()
    try:
        inputs = _load_inputs(
            sdk=sdk,
            resolve_properties=not (external or process_context.is_host_process()),
            disabled=disabled,
            config=config,
            launched=launched,
            machine=machine,
            context=context,
            clients=clients,
            caller=external_caller(env=env),
            home=home,
        )
    except BaseException as exc:
        _sdk_install.mark_load_failed(exc)
        raise
    if named_here:
        # meiva:note
        # The clock this load built from its own configuration replaces the deferred one the
        # identity bound: an SDK process given an explicit `ConfigBoot` must stamp with that
        # configuration's clock, not with the process settings the deferred callable would read.
        from base import telemetry

        telemetry.bind_process_clock(inputs.clock.now)
    load_surface(inputs)
    _bind_installed_catalog(inputs.context)


# meiva:note
# The steps of a load plan that need no new owner: they act on the installation already in the
# slot and on the context the caller holds. `LOAD_SURFACE` is not one of them: it needs the owners
# `LoadInputs` carries and goes through `load_surface`, so asking for it here is a caller bug.
def settle_installed(step: LoadStep, context: MeivaContext | None) -> None:
    from meiva.sdk_surface import sdk_disable

    match step:
        case LoadStep.RAISE_FAILURE:
            sdk_disable.raise_load_failure()
        case LoadStep.BIND_CATALOG:
            _bind_installed_catalog(context)
        case LoadStep.NOTHING:
            return
        case LoadStep.LOAD_SURFACE:
            raise ValueError("a surface load needs its owners: resolve LoadInputs and load_surface")
        case _:
            assert_never(step)


# meiva:note
# The SDK-disable entries this process's environment names. A root that installs the SDK itself
# (the agent host) asks here so the surface it installs honors the same `MEIVA_SDK_DISABLE`
# a launched child does.
def process_disable_entries() -> tuple[str, ...]:
    from meiva.sdk_surface import sdk_disable

    return tuple(sdk_disable.env_entries(os.environ))


# meiva:note
# Everything one surface load reads, resolved by its caller. `disabled` are the SDK-disable
# entries applied before any wrap. `config`, `machine` and `clients` are the owners the
# installation retains, `clock` is the root clock it serves timestamped operations with, `home`
# the MEIVA_HOME its authority reads `.env` from and `catalog` the model facts it hands to
# model consumers. `sampling` is the owner of SDK-call sampling the installation retains and
# `caller` the external tool profile the process opted into, parsed once by the facade.
@dataclass(frozen=True, slots=True)
class LoadInputs:
    sdk: SdkSurface
    resolve_properties: bool
    disabled: tuple[str, ...]
    authority: ConfigAuthority | LaunchedFields
    machine: MachineIdentityReader
    clients: ClientSet
    sampling: SamplingPolicyOwner
    caller: CallerIdentity | None
    clock: Clock
    home: Path
    catalog: ModelCatalog
    provider_keys: ProviderKeys
    context: MeivaContext | None


# meiva:note
# The random generator of an SDK process, built once per load for the sampling owner. Sampling is
# not a secret, so it is a plain `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


def _load_inputs(
    *,
    sdk: SdkSurface,
    resolve_properties: bool,
    disabled: tuple[str, ...],
    config: ConfigBoot | None,
    launched: LaunchedFields | None,
    machine: MachineIdentityReader | None,
    context: MeivaContext | None,
    clients: ClientSet | None,
    caller: CallerIdentity | None,
    home: Path,
) -> LoadInputs:
    from base.lm.factory import process_provider_keys
    from meiva.sdk_surface.extensions import build_sdk_model_catalog

    if launched is not None:
        # meiva:note
        # A launcher that delivered the agent's settings (the exec child) also names the machine,
        # the clients and the clock through its context, and its environment holds the provider
        # keys: nothing here boots configuration.
        machine, clients, clock = _delivered_owners(config, machine, clients, context)
        environ: Mapping[str, str] = os.environ
        authority: ConfigAuthority | LaunchedFields = launched
    else:
        if config is None:
            config = ConfigBoot()
            config.read_process_environment()
        environ = config.process_environment()
        authority = ConfigAuthority.deferred(
            runtime=config.view,
            build_all_domains=config.complete_read_model,
            env_path=home / ".env",
        )
        if machine is None:
            machine = _context_machine(context) or ConfiguredMachineIdentity(config)
        if clients is None:
            clients = derived_clients(config, machine)
            atexit.register(clients.close)
        if context is not None and context.clock_factory is not None:
            clock = context.require_clock()
        else:
            clock = Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS)
    catalog = build_sdk_model_catalog(home, clients, machine)
    sampling = process_sampling_owner(
        context.rng if context is not None and context.rng is not None else _new_rng(),
        environ=environ,
    )
    return LoadInputs(
        sdk=sdk,
        resolve_properties=resolve_properties,
        disabled=disabled,
        authority=authority,
        machine=machine,
        clients=clients,
        sampling=sampling,
        caller=caller,
        clock=clock,
        home=home,
        catalog=catalog,
        provider_keys=process_provider_keys(catalog, environ=environ),
        context=context,
    )


def _delivered_owners(
    config: ConfigBoot | None,
    machine: MachineIdentityReader | None,
    clients: ClientSet | None,
    context: MeivaContext | None,
) -> tuple[MachineIdentityReader, ClientSet, Clock]:
    if config is not None or machine is None or clients is None:
        raise ValueError("delivered settings come with a machine and clients, never a config")
    if context is None or context.clock_factory is None:
        raise ValueError("delivered settings come with a context that carries its clock")
    return machine, clients, context.require_clock()


def _context_machine(context: MeivaContext | None) -> MachineIdentityReader | None:
    return None if context is None else context.machine


def _apply_disable(entries: tuple[str, ...]) -> None:
    from meiva.sdk_surface import sdk_disable

    sdk_disable.apply_entries(list(entries))


def load_surface(inputs: LoadInputs) -> None:
    from meiva.sdk_surface import install as _sdk_install
    from meiva.sdk_surface.extensions import load_extensions

    try:
        _ = load_extensions(
            inputs.sdk,
            resolve_properties=inputs.resolve_properties,
            catalog=inputs.catalog,
            provider_keys=inputs.provider_keys,
            authority=inputs.authority,
            clients=inputs.clients,
            sampling=inputs.sampling,
            clock=inputs.clock,
            external_caller=inputs.caller,
            disabled_entries=inputs.disabled,
        )
    except BaseException as exc:
        _sdk_install.mark_load_failed(exc)
        raise


def initialize_context(
    context: MeivaContext,
    *,
    config: ConfigBoot | None,
    clients: ClientSet | None,
    sdk: SdkSurface = NO_SURFACE,
    launched: LaunchedFields | None = None,
) -> None:
    ensure_sdk_surface_installed(
        context=context,
        config=config,
        launched=launched,
        machine=context.machine,
        clients=clients,
        sdk=sdk,
    )


def _bind_installed_catalog(context: MeivaContext | None) -> None:
    if context is None:
        return
    from meiva.sdk_surface import settings as _settings
    from meiva.sdk_surface.installation import installed

    if installed() is not None:
        catalog = _settings.model_catalog()
        if context.catalog is not catalog:
            process_context.bind_context(replace(context, catalog=catalog))


def _prepare_launched_context(env: Mapping[str, str]) -> MeivaContext:
    context = launched_context(env=env)
    if context is None:
        raise RuntimeError("launched process identity disappeared during SDK initialization")

    atexit.register(context.clients.close)
    process_context.bind_context(context)
    return context


def is_launched_process() -> bool:
    return launched_process(_launch_facts(process_context.bound_context(), os.environ))


def maybe_load_plugins_for_missing(name: str) -> bool:
    from meiva.sdk_surface import agent_identity, sdk_disable

    def facts(*, launched_child: bool | None) -> MissingNameFacts:
        state = _slot_facts()
        return MissingNameFacts(
            private=name.startswith("_"),
            entry_complete=_door_import_complete(),
            failed=state.failed,
            installed=state.installed,
            attempted=state.attempted,
            launched_child=launched_child,
        )

    step = plan_missing_name(facts(launched_child=None))
    if step is MissingNameStep.ASK_LAUNCHED:
        step = plan_missing_name(facts(launched_child=agent_identity.is_launched_child()))
    match step:
        case MissingNameStep.RAISE_FAILURE:
            sdk_disable.raise_load_failure()
            return False
        case MissingNameStep.LOAD:
            ensure_sdk_surface_installed()
            return _slot_facts().installed
        case MissingNameStep.LOADED:
            return True
        case MissingNameStep.IGNORE:
            return False
        case MissingNameStep.ASK_LAUNCHED:
            raise RuntimeError("the missing-name plan asked whether the process was launched twice")
        case _:
            assert_never(step)


def bind_launched_context() -> MeivaContext | None:
    guard_default_logging()
    launched = launched_context(env=os.environ)
    if launched is None:
        return None
    process_context.bind_context(launched)
    atexit.register(launched.clients.close)
    return launched


# meiva:link meiva/self/harness/docs/harness-attach.md
_HARNESS_HANDLE_ENV = "MEIVA_HARNESS_HANDLE"


class HarnessAttachError(ContextOutsideProcessError):
    pass


def harness_failure(exc: BaseException) -> HarnessAttachError:
    return HarnessAttachError(
        f"Meiva SDK could not verify this harness session's identity: {exc}. "
        "Identity-dependent calls such as meiva.agents.spawn and meiva.ui.ask require "
        "this check before running. In a fresh tool command in the active harness, read "
        "meiva.self.AGENT_ID to verify recovery before retrying the operation. If the "
        "check still fails after the harness resumes, report this identity error to "
        "the operator."
    )


def record_harness_failure(exc: BaseException) -> None:
    from meiva.sdk_surface import install as _sdk_install

    guard_default_logging()
    failure = harness_failure(exc)
    try:
        _sdk_install.uninstall()
    except Exception:
        from base.log import logger

        logger.opt(exception=True).warning("rolling back the failed harness attachment failed")
    _sdk_install.mark_load_failed(failure)
    from base.log import logger

    logger.warning(f"harness identity attachment failed: {exc}")
