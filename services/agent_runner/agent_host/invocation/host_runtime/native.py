# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
import asyncio
import logging
import random
from collections.abc import Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import UUID, uuid5

from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import RunnableConfig

from agent.checkpoint import AgentGraph
from agent.execution.parent_facts import HostExecAttachment, ParentFacts
from agent.graph import build_graph
from agent.graph.node_log import flush_node_exit_aggregate
from agent.runtime.native.graph_hooks import CompleteAbort
from agent.runtime.native.session import TurnCheckpoints
from agent.runtime.native_contract import StallTiming
from agent.turn.runloop import emit_error_event, graph_config
from agent.turn.trace_checkpoint import attach_trace_checkpoint_ref
from base.agents.context import MeivaContext, NativeOwnerPrompt
from base.agents.context.clients import ClientSet
from base.agents.context.identity import AgentIdentity
from base.agents.questions.model import OpenQuestion
from base.clock import Clock
from base.clock.ids import new_uuid
from base.config import ConfigBoot
from base.deploy.release.editable_install import current_interpreter_source_root
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.factory import build_chat_model_bound
from base.native_process.runtime_incarnation import (
    HOSTED_WRITE_ACTIVATION_VERSION,
    RuntimeIncarnation,
    RuntimeWriteLease,
)
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S, INTERRUPT_POLL_S
from base.native_process.turn_identity import HostedServiceResources
from base.packages.composer_commands import CommandCatalog
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import EMPTY
from meiva import skills as meiva_skills
from services.agent_runner.agent_host.invocation.host_native import HostNativeTurn
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnNotSubmittedError,
    HostTurnResult,
)

from .config import NodeConfig, read_native_model_key, require_external_directory
from .host_sdk import HostSDKServer
from .interactions.questions import HostQuestions

_log = logging.getLogger(__name__)
_DISCONNECTED_GATEWAY = "http://127.0.0.1:1"
_UNAVAILABLE_SDK = ("files", "mcps", "schedules", "ui.publish", "understand")
_LEGACY_SDK = (
    "agents.send_system_note",
    "agents.spawn",
    "agents.spawn_impl",
    "self.attach",
    "self.compact",
    "self.set_label",
)


def _native_sdk_disable(
    configured: tuple[str, ...], disabled: tuple[str, ...], *, isolated: bool
) -> tuple[str, ...]:
    result_reads = ("agents.get_last_message",) if isolated else ()
    return (*configured, *result_reads, *disabled)


class _GraphHooks:
    emit_error = staticmethod(emit_error_event)
    flush_node_logs = staticmethod(flush_node_exit_aggregate)
    link_trace = staticmethod(attach_trace_checkpoint_ref)

    def configure(self, agent_id: int, ctx: MeivaContext) -> RunnableConfig:
        return graph_config(
            agent_id,
            ["meiva", "host-local"],
            {"agent_id": agent_id, "host_local": True},
            ctx.require_agent().kernel.checkpoint_interval,
            incarnation=ctx.original_incarnation,
        )

    def prepare_abort(
        self,
        _error: Exception,
        _graph: AgentGraph,
        _saver: object,
        _agent_id: int,
        _ctx: MeivaContext,
        _config: RunnableConfig,
    ) -> CompleteAbort | None:
        return None

    def is_settled_abort(self, _error: BaseException, /) -> bool:
        return False


@dataclass(slots=True)
class _EventCount:
    total: int = 0

    def emit(self, _payload: str) -> None:
        self.total += 1


@dataclass(frozen=True, slots=True)
class NativeGraph:
    thread_id: int
    prompt: NativeOwnerPrompt
    parent: ParentFacts
    slices: AgentSlices
    catalog: ModelCatalog
    llm: BaseChatModel | None
    rng: random.Random
    imported: bool = False

    async def execute(
        self,
        executor: HostTurnExecutor,
        request: HostTurnInput,
        *,
        home: Path,
        clock: Clock,
        sdk: HostSDKServer | None = None,
    ) -> HostTurnResult:
        agent = request.inbound.receipt.agent
        llm = self.llm
        if llm is None:
            raise HostTurnNotSubmittedError("Native model is unavailable")
        machine = executor.writes.node.local_node
        generation = uuid5(agent, f"meiva:placement:{request.generation}")
        owner = uuid5(generation, f"meiva:owner:{machine}")
        lease = RuntimeWriteLease(
            new_uuid(self.rng),
            machine,
            "meiva",
            request.generation,
            None,
            HOSTED_WRITE_ACTIVATION_VERSION,
        )
        incarnation = RuntimeIncarnation(self.thread_id, generation, owner, lease)
        binding = await asyncio.to_thread(
            HostNativeTurn.admit, executor, request, incarnation=incarnation
        )
        saver = await asyncio.to_thread(binding.open_saver)
        resources = HostedServiceResources()
        events = _EventCount()

        async def open_questions() -> Sequence[OpenQuestion]:
            return await asyncio.to_thread(HostQuestions(executor.writes, clock.now).read, agent)

        ctx = MeivaContext(
            clock_factory=lambda: clock,
            hosted_resources=await resources.turn(),
            original_incarnation=binding.incarnation,
            claim_native_inbox=binding.claim_inbox,
            native_owner_prompt=replace(self.prompt, open_questions=open_questions),
            agent=self.slices,
            extensions=EMPTY,
            commands=CommandCatalog.system(
                skills=(
                    tuple
                    if "skills" in self.slices.prompt.sdk_disable
                    else partial(meiva_skills.names_under, home=home, environ=self.parent.environ)
                ),
                home=home,
            ),
            catalog=self.catalog,
            identity=AgentIdentity(self.thread_id, owns_loop=True),
            clients=ClientSet(gateway_url=_DISCONNECTED_GATEWAY),
            meiva_home=home,
            user_home=home,
            environ=self.parent.environ,
            rng=self.rng,
            llm=llm,
            event_publisher=events,
        )
        parent = self.parent
        if sdk is not None:
            parent = replace(
                parent,
                host_sdk=HostExecAttachment(
                    sdk.path,
                    partial(
                        sdk.register_native_child,
                        request,
                        self.prompt.workspace,
                        disabled=self.slices.prompt.sdk_disable,
                    ),
                ),
            )
        graph = build_graph(saver, EMPTY, parent=parent, rng=self.rng)
        hooks = _GraphHooks()
        session = TurnCheckpoints(saver, graph, hooks).session(
            self.thread_id,
            ctx,
            StallTiming(
                scan_interval_s=INTERRUPT_POLL_S,
                no_progress_timeout_s=None,
                unwind_timeout_s=CANCEL_UNWIND_TIMEOUT_S,
            ),
            stops=binding.stop_authority(),
        )
        try:
            if self.imported and request.previous is None:
                boundary = await graph.aget_state(hooks.configure(self.thread_id, ctx))
                if boundary.next:
                    raise ValueError("Native import still has executable tasks at its head")
            await session.start()
            async with aclosing(session.updates()) as updates:
                _ = await session.submit(binding.turn)
                observation = await anext(updates)
                _ = await session.reconcile(observation, planned_stop=False)
        finally:
            _ = await session.close()
            await resources.aclose()
        record = await asyncio.to_thread(executor.read, agent, request.inbound.receipt.inbox_id)
        if record is None or record.result is None:
            raise RuntimeError("Native graph did not seal its owner turn")
        _log.debug("Native graph sealed an owner turn with %d local events", events.total)
        return record.result


async def _no_open_questions() -> Sequence[OpenQuestion]:
    return ()


def _model_key_alias(model: str, catalog: ModelCatalog) -> str | None:
    if model not in catalog.models:
        return None
    return next(
        (
            binding.key_env
            for prefix, binding in catalog.bindings.items()
            if model.startswith(prefix)
        ),
        None,
    )


def managed_model_keys(config: NodeConfig, *, home: Path) -> dict[str, str | None]:
    catalog = build_model_catalog(home=home)
    models = {
        entry.model
        for entry in config.agents
        if entry.activate
        and entry.model is not None
        and entry.native is not None
        and entry.native.model_credentials_from_runner
    }
    return {model: _model_key_alias(model, catalog) for model in sorted(models)}


def _bind_native_model(
    model: str,
    slices: AgentSlices,
    catalog: ModelCatalog,
    key_file: Path | None,
    home: Path,
    runner_provider_environment: Mapping[str, str],
) -> BaseChatModel | None:
    alias = _model_key_alias(model, catalog)
    if alias is None:
        _log.warning("Native model %s is not in the configured catalog", model)
        return None
    try:
        keys = (
            ProviderKeys.read((alias,), environ=runner_provider_environment, env_file={})
            if key_file is None
            else ProviderKeys({alias: read_native_model_key(key_file, home=home)})
        )
        if not keys.present(alias):
            _log.warning("Native model credential for %s has not been delivered", model)
            return None
        llm, _ = build_chat_model_bound(
            model,
            overrides=slices.overrides,
            meter=False,
            catalog=catalog,
            keys=keys,
            llm_override="",
        )
        return llm
    except (OSError, ValueError):
        _log.warning("Native model profile %s is unavailable", model)
        return None


_CLUSTER_URL_KEYS = frozenset({"MEIVA_DB_URL", "MEIVA_REDIS_URL"})


# meiva:note
# The native graphs boot reads no cluster database or Redis, so a URL the host inherited is dropped
# rather than handed to it.
def _without_cluster_urls(environ: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in environ.items() if key not in _CLUSTER_URL_KEYS}


def native_graphs(
    config: NodeConfig,
    *,
    home: Path,
    executable: str,
    environ: Mapping[str, str],
    rng: random.Random,
    runner_provider_environment: Mapping[str, str],
) -> dict[UUID, NativeGraph]:
    entries = [
        entry
        for entry in config.agents
        if entry.activate and entry.native is not None and entry.unavailable_policy() is None
    ]
    if not entries:
        return {}
    environment = {
        **_without_cluster_urls(environ),
        "MEIVA_CONFIG_FETCH": "skip",
        "MEIVA_MACHINE_NAME": config.node,
        "MEIVA_GATEWAY_URL": _DISCONNECTED_GATEWAY,
        "MEIVA_TIMEZONE": "UTC",
    }
    boot = ConfigBoot(environment=environment)
    catalog = build_model_catalog(home=home)
    source_root = current_interpreter_source_root(executable)
    graphs: dict[UUID, NativeGraph] = {}
    models: dict[tuple[str, str | None, Path | None], BaseChatModel | None] = {}
    profiles: dict[
        tuple[str, str | None, str, bool, tuple[str, ...], tuple[str, ...]], AgentSlices
    ] = {}
    disabled_sdk = _UNAVAILABLE_SDK + (
        _LEGACY_SDK if config.enable_sdk else ("agents", "self", "ui")
    )
    for entry in entries:
        native, model = entry.native, entry.model
        if native is None or model is None:
            raise ValueError("Native requires its explicit prefix profile and model")
        delivery = entry.user_delivery_mode or native.delivery
        scope = (
            model,
            entry.reasoning_effort,
            delivery,
            entry.eval_isolation,
            entry.eval_network_allowlist,
            entry.sdk_disable,
        )
        if scope not in profiles:
            profiles[scope] = AgentSlices.resolve(
                {
                    "llm_model": model,
                    "user_delivery_mode": delivery,
                    "eval_isolation": entry.eval_isolation,
                    "eval_network_allowlist": entry.eval_network_allowlist,
                    "sdk_disable": _native_sdk_disable(
                        disabled_sdk, entry.sdk_disable, isolated=entry.eval_isolation
                    ),
                    "reasoning_effort": entry.reasoning_effort or "",
                },
                default_reader=lambda _domain, field: boot.get_field(field),
            )
        slices = profiles[scope]
        workspace = require_external_directory(entry.workspace, home=home)
        model_profile = (model, entry.reasoning_effort, native.key_file)
        if model_profile not in models:
            models[model_profile] = _bind_native_model(
                model, slices, catalog, native.key_file, home, runner_provider_environment
            )
        graphs[entry.agent] = NativeGraph(
            native.thread_id,
            NativeOwnerPrompt(workspace, native.label, _no_open_questions),
            ParentFacts(environment, workspace, executable, source_root, ()),
            slices,
            catalog,
            models[model_profile],
            rng,
            imported=entry.migration_receipt_sha256 is not None,
        )
    return graphs
