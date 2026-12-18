# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
import asyncio
import logging
import random
from collections.abc import Callable, Mapping, Sequence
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
from agent.turn.runloop import graph_config
from base.agents.context import MeivaContext, NativeHostPrompt
from base.agents.context.clients import ClientSet
from base.agents.context.extensions import EMPTY
from base.agents.context.identity import AgentIdentity
from base.agents.questions.model import OpenQuestion
from base.clock import Clock
from base.clock.ids import new_uuid
from base.cluster.machine import MachineFacts
from base.config.environment_read import environment_field_reader
from base.host.env.agent_slices import AgentSlices
from base.host.env.dotenv_boot import load_meiva_env
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.factory import build_chat_model_bound
from base.lm.providers.registry import build_model_catalog
from base.native_process.runtime_incarnation import (
    HOSTED_WRITE_ACTIVATION_VERSION,
    RuntimeIncarnation,
    RuntimeWriteLease,
)
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S, INTERRUPT_POLL_S
from base.native_process.turn_identity import HostedServiceResources
from base.packages.composer_commands import CommandCatalog
from base.toolchain.editable_install import current_interpreter_source_root
from meiva import skills as meiva_skills
from services.agent_runner.agent_host.invocation.host_native import HostNativeTurn
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnNotSubmittedError,
    HostTurnResult,
)

from .config import AgentConfig, NodeConfig, read_native_model_key, require_external_directory
from .interactions.questions import HostQuestions
from .peer.agent_label import shown_labels
from .sdk.host_sdk import HostSDKServer

_log = logging.getLogger(__name__)
_UNAVAILABLE_SDK = ("files", "mcps", "schedules", "understand")
_LEGACY_SDK = (
    "agents.spawn",
    "agents.spawn_impl",
    "self.attach",
    "self.compact",
)


class _GraphHooks:
    flush_node_logs = staticmethod(flush_node_exit_aggregate)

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


# meiva:note
# Why a native model could not be bound at host start. Each turn the agent then receives fails as
# not submitted with this reason, so the operator reads which credential to supply on the turn itself.
@dataclass(frozen=True, slots=True)
class NativeModelUnavailable:
    reason: str


@dataclass(frozen=True, slots=True)
class NativeGraph:
    thread_id: int
    prompt: NativeHostPrompt
    parent: ParentFacts
    slices: AgentSlices
    catalog: ModelCatalog
    llm: BaseChatModel | NativeModelUnavailable
    rng: random.Random
    provider_keys: ProviderKeys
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
        if isinstance(llm, NativeModelUnavailable):
            raise HostTurnNotSubmittedError(llm.reason)
        host_name = executor.writes.node.local_node
        # The incarnation id and lease epoch once derived from the retired placement generation,
        # always 0. Native checkpoints persist both, so they keep that value.
        generation = uuid5(agent, "meiva:placement:0")
        owner = uuid5(generation, f"meiva:owner:{host_name}")
        lease = RuntimeWriteLease(
            new_uuid(self.rng),
            host_name,
            "meiva",
            0,
            None,
            HOSTED_WRITE_ACTIVATION_VERSION,
        )
        incarnation = RuntimeIncarnation(self.thread_id, generation, owner, lease)
        binding = await asyncio.to_thread(
            HostNativeTurn.admit, executor, request, incarnation=incarnation
        )
        saver = await asyncio.to_thread(binding.open_saver)
        resources = HostedServiceResources()

        async def open_questions() -> Sequence[OpenQuestion]:
            return await asyncio.to_thread(HostQuestions(executor.writes, clock.now).read, agent)

        birth = self.prompt.label
        shown = await asyncio.to_thread(shown_labels, executor.writes, (agent,), lambda _a: birth)

        ctx = MeivaContext(
            clock_factory=lambda: clock,
            hosted_resources=await resources.turn(),
            original_incarnation=binding.incarnation,
            claim_native_inbox=binding.claim_inbox,
            native_host_prompt=replace(
                self.prompt,
                label=shown[agent],
                open_questions=open_questions,
                inbound_notes=request.opening_notes,
                agent_uuid=agent,
            ),
            agent=self.slices,
            extensions=(
                EMPTY if request.hosted_context is None else request.hosted_context.extensions
            ),
            hosted_context=request.hosted_context,
            machine=MachineFacts.of(name=host_name, role="agent-runner"),
            commands=CommandCatalog.system(
                skills=(
                    tuple
                    if "skills" in self.slices.prompt.sdk_disable
                    else partial(meiva_skills.names_under, home=home, environ=self.parent.environ)
                ),
                home=home,
                read_field=self.slices.read,
            ),
            catalog=self.catalog,
            provider_keys=self.provider_keys,
            identity=AgentIdentity(self.thread_id, owns_loop=True),
            clients=ClientSet(),
            meiva_home=home,
            user_home=home,
            environ=self.parent.environ,
            rng=self.rng,
            llm=llm,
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
            raise RuntimeError("Native graph did not seal its host turn")
        return record.result


def require_native_model(graph: NativeGraph) -> NativeGraph:
    match graph.llm:
        case NativeModelUnavailable(reason):
            raise ValueError(reason)
        case _:
            return graph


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
) -> BaseChatModel | NativeModelUnavailable:
    alias = _model_key_alias(model, catalog)
    if alias is None:
        return _unavailable(f"native model {model} is not in the configured catalog")
    try:
        keys = (
            ProviderKeys.read((alias,), environ=runner_provider_environment, env_file={})
            if key_file is None
            else ProviderKeys({alias: read_native_model_key(key_file, home=home)})
        )
        if not keys.present(alias):
            return _unavailable(f"missing model credential {alias} for {model}")
        llm, _ = build_chat_model_bound(
            model,
            overrides=slices.overrides,
            meter=False,
            catalog=catalog,
            keys=keys,
            llm_override="",
        )
        return llm
    except (OSError, ValueError) as error:
        return _unavailable(f"native model profile {model} is unavailable ({type(error).__name__})")


def _unavailable(reason: str) -> NativeModelUnavailable:
    _log.warning("Native model unbound: %s", reason)
    return NativeModelUnavailable(reason)


# meiva:note
# The launch facts every native exec child inherits: the host's stripped environment, this node's
# name and the system timezone, which is the authority, as `TZ`. The host resolved the zone once; the
# child does not guess one.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
def native_child_environment(
    environ: Mapping[str, str], *, node: str, timezone: str
) -> dict[str, str]:
    return {**environ, "MEIVA_MACHINE_NAME": node, "TZ": timezone}


def _entry_slices(
    entry: AgentConfig,
    *,
    model: str,
    profiles: dict[tuple[str, str | None], AgentSlices],
    disabled_sdk: tuple[str, ...],
    read_default: Callable[[str, str], object],
) -> AgentSlices:
    """The agent's resolved settings slices, shared by every entry with the same profile."""
    scope = (model, entry.reasoning_effort)
    if scope not in profiles:
        profiles[scope] = AgentSlices.resolve(
            {
                "llm_model": model,
                "sdk_disable": disabled_sdk,
                "reasoning_effort": entry.reasoning_effort or "",
            },
            default_reader=read_default,
        )
    return profiles[scope]


def native_graphs(
    config: NodeConfig,
    *,
    home: Path,
    executable: str,
    environ: Mapping[str, str],
    rng: random.Random,
    runner_provider_environment: Mapping[str, str],
    timezone: str,
) -> dict[UUID, NativeGraph]:
    entries = [entry for entry in config.agents if entry.activate and entry.native is not None]
    if not entries:
        return {}
    environment = native_child_environment(environ, node=config.node, timezone=timezone)
    # meiva:note
    # The defaults an agent's unpinned settings fall back to: this environment plus the home's
    # `.env` it names, loaded into the same mapping the children are launched with.
    load_meiva_env(environment, home=Path(environment.get("MEIVA_HOME") or home))
    read_default = environment_field_reader(environment)
    catalog = build_model_catalog(home=home)
    keys = ProviderKeys.read(
        catalog.key_envs, environ=runner_provider_environment, env_file=environment
    )
    source_root = current_interpreter_source_root(executable)
    graphs: dict[UUID, NativeGraph] = {}
    models: dict[tuple[str, str | None, Path | None], BaseChatModel | NativeModelUnavailable] = {}
    profiles: dict[tuple[str, str | None], AgentSlices] = {}
    disabled_sdk = _UNAVAILABLE_SDK + (
        _LEGACY_SDK if config.enable_sdk else ("agents", "self", "ui")
    )
    for entry in entries:
        native, model = entry.native, entry.model
        if native is None or model is None:
            raise ValueError("Native requires its explicit prefix profile and model")
        slices = _entry_slices(
            entry,
            model=model,
            profiles=profiles,
            disabled_sdk=disabled_sdk,
            read_default=read_default,
        )
        workspace = require_external_directory(entry.workspace, home=home)
        model_profile = (model, entry.reasoning_effort, native.key_file)
        if model_profile not in models:
            models[model_profile] = _bind_native_model(
                model, slices, catalog, native.key_file, home, runner_provider_environment
            )
        graphs[entry.agent] = NativeGraph(
            native.thread_id,
            NativeHostPrompt(workspace, entry.birth_label(), _no_open_questions),
            ParentFacts(environment, workspace, executable, source_root, (), config.node),
            slices,
            catalog,
            models[model_profile],
            rng,
            keys,
            imported=entry.migration_receipt_sha256 is not None,
        )
    return graphs
