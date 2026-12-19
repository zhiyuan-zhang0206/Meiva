# meiva:note
# The SDK entry completes its own namespace imports before allowing the lazy SDK installation.
# A bare non-agent import leaves context unbound and does not import database, Redis,
# HTTP or model connection stacks. The SDK boot builds no database or Redis client: the
# process clients it assembles carry only a database factory a root hands over. Process
# clients retain their supplied configuration and build connections only on first use;
# installation clients outlive an attachment, while bound calls retain the attachment's
# own clients. A reload must preserve the first-loaded code image and process-context
# slots instead of relabeling or clearing already-running code.
# meiva:link meiva/docs/boot-contracts.md

from __future__ import annotations

import atexit
import os
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import assert_never

from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.identity import AgentIdentity
from base.agents.messages.external_caller import external_caller
from base.agents.sdk import call_policy
from base.agents.sdk.call_policy import SamplingPolicyOwner
from base.api_contracts.agent_contract import (
    DEFAULT_HARNESS,
    HarnessAdapterKind,
    harness_adapter_facts,
)
from base.api_contracts.caller_identity import CallerIdentity
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.system_zone import system_clock
from base.cluster.machine import MachineFacts, MachineIdentityReader
from base.host.boundary.untyped import object_mapping
from base.host.credentials import CredentialSource, HostCredentials
from base.host.env.agent_env import AGENT_ID_ENV
from base.host.env.agent_slices import CHILD_SETTING_NAMES, LaunchedFields, setting_default
from base.lm.catalog import ModelCatalog
from base.log import guard_default_logging
from base.paths.home import user_home
from meiva.mcps import McpClients
from meiva.mcps.config import MCP_CONNECT_TIMEOUT_SECONDS
from meiva.sdk_surface import meiva_module, process_context
from meiva.sdk_surface.installation import NO_SURFACE, SdkSurface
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
from meiva.sdk_surface.settings import FieldReader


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
# What the clients of one SDK process read on first use: the MCP request timeout. A process the
# host launched waits the module's request timeout (`launched`); nothing is read at construction,
# so a root builds its clients before anything has to be readable.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
@dataclass(frozen=True, slots=True)
class ClientInputs:
    mcp_connect_timeout_seconds: Callable[[], float]

    @classmethod
    def launched(cls) -> ClientInputs:
        return cls(mcp_connect_timeout_seconds=lambda: MCP_CONNECT_TIMEOUT_SECONDS)


# meiva:note
# The wall clock of a launched process: UTC instants, formatted for people in the system timezone
# (`TZ` in `environment` when the launcher set one, else the operating system's zone).
def launched_clock(environment: Mapping[str, str]) -> Clock:
    return system_clock(environment)


# meiva:note
# The machine a launched process acts on: the node name its launcher states in the launch
# environment (`MEIVA_MACHINE_NAME`). A launched process serves no machine role of its own. A
# launch without the name raises at the first read of it, not at construction.
def launched_machine(environment: Mapping[str, str]) -> MachineFacts:
    return MachineFacts.of(name=environment.get("MEIVA_MACHINE_NAME", ""), role=())


# meiva:note
# The clients one SDK process owner builds from its inputs. Nothing connects at construction: the
# MCP client set builds on first use, reading `inputs` then, in the `home` the root names (else the
# process home). The SDK builds no database or Redis client of its own.
def process_clients(*, inputs: ClientInputs, home: Path | None = None) -> ClientSet:
    # meiva:note
    # The MCP client set reads its request timeout once, when the first MCP call builds it.
    def mcp_clients() -> McpClients:
        from base.paths.home import resolve_meiva_home

        return McpClients.for_home(
            home if home is not None else resolve_meiva_home(),
            inputs.mcp_connect_timeout_seconds(),
            timers=SYSTEM_TIMERS,
        )

    return ClientSet(factories={McpClients: mcp_clients})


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
    rng = _new_rng()
    return MeivaContext(
        identity=AgentIdentity(
            agent_id=agent_id,
            owns_loop=False,
            actor=None if schedule_id is None else f"schedule:{int(schedule_id)}",
        ),
        harness=DEFAULT_HARNESS,
        clients=process_clients(inputs=ClientInputs.launched()),
        machine=machine,
        clock_factory=lambda: clock,
        user_home=user_home(),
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
# The clock an SDK process states before it has built one: the callable reads this process's
# launched clock the first time an event is actually stamped, so binding the identity reads
# nothing, and a process that never stamps anything never pays for the read.
def deferred_clock_now() -> datetime:
    return launched_clock(os.environ).now()


# meiva:note
# The clock a process that used the SDK without a boot seam stamps its usage rows with, bound on
# plugin load, not on `import meiva`. `deferred_clock_now` states how to read it without reading
# it, and the load rebinds the clock it builds from its own configuration once it has one. A
# process that bound its own clock keeps it. True when this call bound it.
def bind_sdk_clock() -> bool:
    from base import telemetry

    return telemetry.bind_process_clock_if_unbound(deferred_clock_now)


# meiva:note
# Idempotently install the SDK surface of this process; the facade `meiva.ensure_sdk_surface_installed`
# forwards here. This is the place that reads the process: the installation slot, the bound
# context and the launch environment become `LoadFacts`, `plan_load` chooses the step, and only a
# plan that loads a surface resolves the owners it needs (`LoadInputs`) before `load_surface`
# installs them. Every other step is settled by `settle_installed` from the step and the context
# alone. `sdk` is what the process root adds to the framework surface (the exec child names the
# wraps and skill roots of its own built-in features). A `clients` set the caller supplies is the
# one the load's model catalog is built with; none supplied means the load builds its own cold set
# and closes it at interpreter exit, so an attachment's shorter-lived clients are never borrowed.
def ensure_sdk_surface_installed(
    *,
    launched: LaunchedFields | None = None,
    machine: MachineIdentityReader | None = None,
    context: MeivaContext | None = None,
    clients: ClientSet | None = None,
    sdk: SdkSurface = NO_SURFACE,
    credentials: HostCredentials | None = None,
) -> None:
    from base import paths
    from meiva.sdk_surface import install as _sdk_install

    guard_default_logging()
    if context is not None:
        process_context.bind_context(context)
    else:
        context = process_context.bound_context()
    env = os.environ
    external = (
        context is not None
        and harness_adapter_facts(context.harness).kind is HarnessAdapterKind.EXTERNAL_CLI
    )
    home = paths.meiva_home()
    clock_bound_here = bind_sdk_clock()
    state = _slot_facts()
    plan = plan_load(
        LoadFacts(
            installed=state.installed,
            attempted=state.attempted,
            failed=state.failed,
            config_supplied=launched is not None,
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
            launched=launched,
            machine=machine,
            context=context,
            clients=clients,
            caller=external_caller(env=env),
            home=home,
            credentials=credentials,
        )
    except BaseException as exc:
        _sdk_install.mark_load_failed(exc)
        raise
    if clock_bound_here:
        # meiva:note
        # The clock this load resolved (the bound context's, else the launched clock) replaces the
        # deferred one bound above, so usage rows stamp with the clock the SDK serves.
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
# entries applied before any wrap. `authority` (the agent settings) and `machine` are the owners
# the installation retains, `clients` the set its model catalog is built with, `clock` is the root clock it serves timestamped operations
# with, `home` the MEIVA_HOME and `catalog` the model facts it hands to model consumers. `sampling` is the owner of SDK-call sampling the installation retains and
# `caller` the external tool profile the process opted into, parsed once by the facade.
@dataclass(frozen=True, slots=True)
class LoadInputs:
    sdk: SdkSurface
    resolve_properties: bool
    disabled: tuple[str, ...]
    authority: FieldReader
    machine: MachineIdentityReader
    clients: ClientSet
    sampling: SamplingPolicyOwner
    caller: CallerIdentity | None
    clock: Clock
    home: Path
    catalog: ModelCatalog
    credentials: CredentialSource
    context: MeivaContext | None


# meiva:note
# The random generator of an SDK process, built once per load for the sampling owner. Sampling is
# not a secret, so it is a plain `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


# meiva:note
# The agent settings of an SDK process its launcher delivered none to (a schedule script, a
# harness CLI's SDK process, a user's script): each setting's code default. Delivered
# launch settings still win over these (`agent_setting`). No `.env` is read.
def default_fields() -> LaunchedFields:
    return LaunchedFields({name: setting_default(name) for name in CHILD_SETTING_NAMES})


def _load_inputs(
    *,
    sdk: SdkSurface,
    resolve_properties: bool,
    disabled: tuple[str, ...],
    launched: LaunchedFields | None,
    machine: MachineIdentityReader | None,
    context: MeivaContext | None,
    clients: ClientSet | None,
    caller: CallerIdentity | None,
    home: Path,
    credentials: HostCredentials | None = None,
) -> LoadInputs:
    from base.paths.home import user_home
    from meiva.sdk_surface.extensions import build_sdk_model_catalog

    # meiva:note
    # The exec child delivers its agent's settings; any other process reads the code defaults.
    # Machine, clock and clients are the caller's or the bound context's, else the launched ones
    # this process's environment names. Provider keys are read from that environment.
    authority: FieldReader = launched if launched is not None else default_fields()
    if machine is None:
        machine = _context_machine(context) or launched_machine(os.environ)
    if context is not None and context.clock_factory is not None:
        clock = context.require_clock()
    else:
        clock = launched_clock(os.environ)
    if clients is None:
        clients = process_clients(inputs=ClientInputs.launched())
        atexit.register(clients.close)
    catalog = build_sdk_model_catalog(home, clients, machine)
    sampling = process_sampling_owner(
        context.rng if context is not None and context.rng is not None else _new_rng(),
        environ=os.environ,
    )
    credential_environ = (
        context.environ if context is not None and context.environ is not None else os.environ
    )
    credential_user_home = (
        context.user_home if context is not None and context.user_home is not None else user_home()
    )
    credential_source = (
        CredentialSource.fixed(credentials)
        if credentials is not None
        else CredentialSource.from_environment(
            environ=credential_environ,
            user_home=credential_user_home,
            uid=os.geteuid(),
        )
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
        credentials=credential_source,
        context=context,
    )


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
            credentials=inputs.credentials,
            authority=inputs.authority,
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
    clients: ClientSet | None,
    sdk: SdkSurface = NO_SURFACE,
    launched: LaunchedFields | None = None,
    credentials: HostCredentials | None = None,
) -> None:
    ensure_sdk_surface_installed(
        context=context,
        launched=launched,
        machine=context.machine,
        clients=clients,
        sdk=sdk,
        credentials=credentials,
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
