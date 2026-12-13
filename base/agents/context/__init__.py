# meiva:note
# Run-scoped dependency context — what one graph run is handed.
#
# The agent host builds an `MeivaContext` for each turn task and passes it via
# `graph.ainvoke(input, context=ctx)`. Graph nodes have the signature
# `(state, runtime: Runtime[MeivaContext], config: RunnableConfig)` and read their
# dependencies as `runtime.context.X`:
#
# - **handles** the host built and owns: `llm`, `event_publisher`, `ops_pool`, the cluster
#   `db` (`Database`) and `bus` (`EventBus`, or `bus_factory` for a root that builds its one bus on
#   first use) — a node that touches a handle expects it non-None;
#   the eval driver and tests populate only the ones their path needs;
# - **`agent`**: the agent's resolved per-turn configuration (`AgentSlices`, see
#   `base.host.env.agent_slices`), built by the host when the turn starts;
# - **`extensions`**: the plugins' contributions, held by the host that loaded them;
# - **`commands`**: the composer commands the host serves, which the claim node expands a chat
#   inbound's `/name` through;
# - **`identity`**: who the run acts as (`AgentIdentity`);
# - **`clients`**: the lazily-built connections the process holds (SQL, Redis, gateway HTTP, and the
#   SDK layer's own), closed with `close()`.
# - **`machine`**: the composition root's read-only machine identity, shared with its database,
#   logger and event pipeline. It can be supplied without an agent or live clients;
#   `require_machine()` rejects a context that did not receive one.
# - **root values** (`user_home`, `meiva_home`, `environ`, `rng`): what the process's composition
#   root read or built once, for code below it to ask by `require_*()` instead of reading the
#   account's home, resolving `MEIVA_HOME`, reading `os.environ` or constructing a generator itself.
# - **host-held state** the graph reads or writes across turns: `turn_progress`.
#   The host builds each once and hands the same object to every turn it runs;
#   a context built without them (the eval driver, a test) carries private ones.
#
# The exec child holds the same type. The host puts `describe()` of the turn's context in the exec
# request envelope and the child builds its instance with `from_description()`, so agent code reads
# the identity the host's turn carries (`meiva.context`). Only what is serializable and not secret
# crosses (identity, the gateway endpoint); a connection the child needs it builds itself, on first
# use, from its own settings and environment, and releases when the process ends.
#
# `frozen=True`: context is read-only during a run. If you need mutable state, split it into a
# separate dataclass.

from __future__ import annotations

import asyncio
import enum
import random
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence, Sized
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, Self

from base.agents.context.clients import ClientSet, LazyConnection
from base.agents.context.identity import AgentIdentity
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.observation.turn_progress import TurnProgress
from base.agents.sdk.capture import SdkCaptureOwner
from base.agents.sdk.operation_ids import OperationIds
from base.agents.sdk.tally import SdkCallTally
from base.api_contracts.agent_contract import Harness
from base.api_contracts.preparation import HookPayload
from base.api_contracts.usage import ExternalUsageStage, ExternalUsageTurn, ScheduledUsageReceipt
from base.clock import Clock, Timers
from base.clock.ids import new_uuid
from base.cluster.machine import MachineIdentityReader
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.harness import BridgeEvent
from base.lm.harness.engine import TurnEngine
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.native_process.turn_identity import HostedTurnResources, NativeTurn

__all__ = [
    "BusFactory",
    "ContextCaptureOwner",
    "MeivaContext",
    "NativeOwnerPrompt",
    "agent_id_from_config",
    "deferred_event_bus",
]

# The handle types are annotations only: the exec child builds this same type from its request
# envelope, and its start must not import psycopg / redis / langchain for handles it never holds.
if TYPE_CHECKING:
    import httpx
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.runnables import RunnableConfig
    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from base.agents.questions.model import OpenQuestion
    from base.config import ConfigBoot
    from base.db import Database
    from base.events.live.bus import EventBus
    from base.events.live.publisher import AgentEventPublisher
    from base.host.env.agent_slices import AgentSlices
    from base.packages.composer_commands import CommandCatalog
    from base.packages.plugins.extensions import ExtensionRegistry
    from base.telemetry.delivery.receipts import Event


# meiva:note
# What builds a root's one event bus when the context first needs it (`MeivaContext.bus_factory`).
# The alias is evaluated lazily, so naming the bus type here does not import the Redis stack.
type BusFactory = Callable[[], EventBus]


# meiva:note
# The exclusive attachment owning admission and direct local audit capture.
class ContextCaptureOwner(SdkCaptureOwner, Protocol):
    def capture_local_event(self, event: Event) -> Event: ...


# meiva:note
# The `bus_factory` of a process root that has no bus at start and must not import the Redis stack
# to get one: the first call builds an `EventBus` over `boot`'s data-plane configuration, drawing
# its retry jitter from `rng`, and every later call answers that same bus. Nothing connects until
# the bus is used.
def deferred_event_bus(boot: ConfigBoot, *, rng: random.Random, timers: Timers) -> BusFactory:
    lock = threading.Lock()
    built: list[EventBus] = []

    def bus() -> EventBus:
        with lock:
            if not built:
                from base.events.live.bus import EventBus, event_bus_config_from_config

                built.append(EventBus(event_bus_config_from_config(boot), rng=rng, timers=timers))
            return built[0]

    return bus


def agent_id_from_config(
    config: RunnableConfig,
) -> int:  # returns agent_id (LangGraph config key name must be agent_id)
    """Read agent_id (required) from RunnableConfig (LangGraph checkpointer standard).

    LangGraph's `RunnableConfig` is `TypedDict(total=False)` — all fields are
    NotRequired, pyright does not allow direct `config["configurable"]["thread_id"]`
    indexing. This helper centralizes type: ignore + int conversion + fail-fast:
    missing 'configurable' or missing 'agent_id' raises KeyError immediately,
    no fallback.
    """
    return int(config["configurable"]["thread_id"])  # type: ignore[typeddict-item]  # LangGraph mandates key name, value = agent_id


# meiva:note
# What `MeivaContext.__repr__` shows of one field: its kind, never what it holds. A context is
# the object an agent reaches for when it wants "the context", and `environ` is this process's
# whole environment — every provider key, bot token and database URL in it. A dataclass prints
# its fields' values, so `repr(context)` printed all of them: 192,688 characters out of one
# `meiva.help(meiva.context)` on 2026-11-02, this process's keys included. A collection shows
# how many entries it holds, an object its type, and only a value that cannot carry a credential
# (a number, an enum, a path) shows itself. A string never shows itself, whatever its length: a
# credential is a string.
def _printed_value(value: object) -> str:
    if value is None:
        return "None"
    if isinstance(value, Sized) and not isinstance(value, str | bytes):
        return f"<{len(value)} entries>"
    if isinstance(value, (bool, int, float, enum.Enum, Path)):
        return repr(value)
    return f"<{type(value).__name__}>"


@dataclass(frozen=True, slots=True)
class NativeOwnerPrompt:
    workspace: Path
    label: str | None
    open_questions: Callable[[], Awaitable[Sequence[OpenQuestion]]]

    def __post_init__(self) -> None:
        if not self.workspace.is_absolute():
            raise ValueError("Native owner prompt requires an absolute workspace")


@dataclass(frozen=True)
class MeivaContext:
    """Run-scoped dependency bundle — see module docstring."""

    # ── handles (host-built; all Optional so the eval driver and tests can build a
    # context with just the ones their path touches) ──

    preparation_journal_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, kw_only=True, repr=False, compare=False
    )

    preparation_state_write: Callable[[str, str, HookPayload], None] | None = field(
        default=None, kw_only=True
    )

    llm: BaseChatModel | None = None
    """LLM provider (Anthropic / DeepSeek / etc). Required by graph runtime
    (llm_node + claim node's compact path); graph entry points assert
    non-None at function start."""

    catalog: ModelCatalog | None = None
    """Provider facts built and retained by this run's process composition root."""

    usage_receipts: ScheduledUsageReceipt | None = None
    seal_native_usage: bool = False
    stage_external_usage: Callable[[ExternalUsageTurn], Awaitable[ExternalUsageStage]] | None = None

    # meiva:note
    # The provider API keys this run's process composition root holds, for the decision calls
    # a node makes.
    provider_keys: ProviderKeys | None = None

    event_publisher: AgentEventPublisher | None = None
    """Best-effort SSE event fan-out (chat / reasoning / code deltas, exec
    output chunks, timeline snapshots). Required by graph runtime; graph entry
    points assert non-None. `emit()` is non-blocking, so a slow central Redis
    degrades the live view instead of stalling the agent's control flow (the
    exec poll loop that watches cancel/deadline, the llm stream loop)."""

    observe_external_timeline: Callable[[BridgeEvent, str | None], Awaitable[bool]] | None = None
    flush_external_timeline: Callable[[], Awaitable[bool]] | None = None
    seal_external_input_pickup: (
        Callable[
            [AsyncConnection, Sequence[int], Literal["live", "recovery"]], Awaitable[int | None]
        ]
        | None
    ) = None
    publish_external_input_pickup: Callable[[int], Awaitable[None]] | None = None

    ops_pool: AsyncConnectionPool | None = None
    """Pool for all kernel-side transactional SQL (claim_inbound_batch /
    finalize_claimed_inbounds / lifecycle settlement). The
    pool's `check_connection` health-checks every borrowed conn and
    transparently reconnects when the remote PG / PgBouncer evicts an idle
    conn — single-conn alternative silently dies after server idle timeout
    (agent 57 lost 5h of checkpoints exactly this way). Eval container path does
    not need an inbound queue (graph runs one round of ainvoke per case);
    pass None without a claim reader to take the container early-return
    path without touching the queue."""

    @property
    def native_turn(self) -> NativeTurn | None:
        return self.hosted_resources.native_turn if self.hosted_resources is not None else None

    db: Database | None = None
    """The cluster Postgres handle, for the code a node calls that opens its own connection."""

    clock_factory: Callable[[], Clock] | None = None
    """Build the current clock from this process owner's configuration at each use."""

    machine: MachineIdentityReader | None = None
    """Machine identity retained by the composition root; independent of agent identity."""

    def require_machine(self) -> MachineIdentityReader:
        """Read this root's machine owner; partial contexts fail without a fallback."""
        if self.machine is None:
            raise RuntimeError(
                "this MeivaContext carries no MachineIdentityReader (ctx.machine is None)"
            )
        return self.machine

    def require_clock(self) -> Clock:
        """Read the process owner's current clock; a partial context fails at first use."""
        if self.clock_factory is None:
            raise RuntimeError("this MeivaContext carries no clock factory")
        return self.clock_factory()

    # meiva:note
    # The invoking user's home directory, which the root fills when it builds the context
    # (`meiva/boot.py` for an SDK process, the agent host's root for a hosted agent). Code that
    # needs it asks `require_user_home()` instead of reading `Path.home()` itself. It is the
    # operating-system account's home (`~`); the Meiva home is `meiva_home`.
    user_home: Path | None = None

    # meiva:note
    # The Meiva home of the cluster this process works in (`MEIVA_HOME`: config, logs, skills and
    # the data under them), which the root fills with the home it resolved once at its entry. Code
    # that needs it asks `require_meiva_home()` instead of resolving the home a second way.
    meiva_home: Path | None = None

    # meiva:note
    # The random source of this process, which the root fills with the generator it builds once:
    # general entropy for retry jitter, idempotency keys and identifiers no secret rides on.
    # Minting that is security-relevant (relay tokens, session keys, passphrases) does not draw
    # from the context; the root passes that code a `random.SystemRandom` argument of its own. A
    # root that needs this generator unpredictable and not copied by a fork hands in a
    # `random.SystemRandom` here too.
    rng: random.Random | None = None

    # meiva:note
    # The environment this process was launched with, which the root fills with the mapping it read
    # at its entry (`meiva/boot.py`: the launch mapping for a launched child, `os.environ` for an
    # owned external process). Code that forwards an environment to a child — a shell session, a
    # watcher — asks `require_environ()` instead of reading `os.environ` itself, so a test drives
    # what a child inherits the same way it drives the clock or the home.
    environ: Mapping[str, str] | None = None

    # meiva:note
    # Read the user home the root recorded; a partial context fails at first use, with no fallback
    # to the process's own home.
    def require_user_home(self) -> Path:
        if self.user_home is None:
            raise RuntimeError("this MeivaContext carries no user home")
        return self.user_home

    # meiva:note
    # Read the Meiva home the root recorded; a partial context fails at first use, with no
    # fallback to resolving the home from the environment.
    def require_meiva_home(self) -> Path:
        if self.meiva_home is None:
            raise RuntimeError("this MeivaContext carries no Meiva home")
        return self.meiva_home

    # meiva:note
    # Read the random source the root recorded; a partial context fails at first use, with no
    # fallback to a generator of its own.
    def require_rng(self) -> random.Random:
        if self.rng is None:
            raise RuntimeError("this MeivaContext carries no random generator")
        return self.rng

    # meiva:note
    # Read the process environment the root recorded; a partial context fails at first use, with no
    # fallback to the process's own environment. Nothing on this path guesses a value for a child.
    def require_environ(self) -> Mapping[str, str]:
        if self.environ is None:
            raise RuntimeError(
                "this MeivaContext carries no process environment, and the caller is about to "
                "hand one to a child process (a shell session, a watcher). Falling back to this "
                "process's own environment would give the child the environment of whatever "
                "started it — a test would inherit the developer's shell, a launched script the "
                "wrong home or virtualenv — so the refusal names the missing value instead"
            )
        return self.environ

    # meiva:note
    # Mint a fresh version-4 identifier from the root's generator, as the 32-character hex form
    # the CLI runtime uses (`new_uuid(rng).hex`). A partial context fails at
    # first use, with no fallback to a generator of its own.
    def require_new_id(self) -> str:
        return new_uuid(self.require_rng()).hex

    # meiva:note
    # The message-timestamp policy of the unit of work that asks: this owner's clock and the
    # agent's `general.message_timestamps`, read once.
    def timestamp_policy(self) -> TimestampPolicy:
        enabled = self.require_agent().read("general", "message_timestamps")
        if not enabled and self.clock_factory is None:
            return TimestampPolicy.off()
        return TimestampPolicy.from_clock(self.require_clock(), timestamps_enabled=enabled)

    bus: EventBus | None = None
    """The cluster Redis / live-events handle, for the same."""

    # meiva:note
    # The root's one event bus, for a process whose root must not import the Redis stack at start
    # (an exec child, a script an agent launched): the factory builds the bus on first
    # `require_bus()` and answers the same one afterwards. A root that already holds a bus passes
    # `bus` instead.
    bus_factory: BusFactory | None = None

    agent: AgentSlices | None = None
    exec_model: str | None = field(default=None, kw_only=True)
    """This agent's per-turn configuration, resolved by the host when the turn starts."""

    extensions: ExtensionRegistry | None = None
    """What the enabled plugins contribute (prompt sections, context notes), as the loader built it
    for this host. None for the eval driver and tests that run no plugins (`plugin_registry`)."""

    commands: CommandCatalog | None = None
    """The composer commands the host serves (`/name` templates and skill-as-commands). The host
    that claims chat inbounds sets it; the exec child, the eval driver and tests that claim
    nothing leave it None."""

    identity: AgentIdentity | None = None
    """Who this run acts as. The host sets it for a turn it serves; the exec child and a launched
    script get theirs from a description, an external controller's carries its lease."""

    original_incarnation: RuntimeIncarnation | None = None
    """The exact admission this run received; never refreshed from a replacement row."""

    claim_native_inbox: Callable[[], Awaitable[list[ClaimedInbound]]] | None = None
    native_owner_prompt: NativeOwnerPrompt | None = None

    def builds_standing_context(self) -> bool:
        if self.native_owner_prompt is None:
            if self.ops_pool is None and self.claim_native_inbox is not None:
                raise RuntimeError("Native owner graph requires standing context")
            return self.ops_pool is not None
        if self.claim_native_inbox is None or self.ops_pool is not None or self.db is not None:
            raise RuntimeError("Native owner standing context requires an inbox without PostgreSQL")
        return True

    def agent_workspace(self, agent_id: int) -> Path:
        owner = self.native_owner_prompt
        if owner is not None:
            if self.require_identity().agent_id != agent_id:
                raise ValueError("Native owner workspace belongs to a different agent")
            return owner.workspace
        from base.paths import workspace_dir

        return workspace_dir(agent_id, home=self.require_meiva_home())

    hosted_resources: HostedTurnResources | None = None
    """The actual turn's domains and late completions, shared by copied contexts."""

    def require_original_incarnation(self, agent_id: int) -> RuntimeIncarnation:
        """Require an explicit original admission for an owned native operation."""
        if self.original_incarnation is None:
            raise RuntimeError("this MeivaContext carries no original RuntimeIncarnation")
        return self.original_incarnation.require_agent(agent_id)

    # meiva:note
    # Which turn engine this run executes on. A context that names none runs the built-in
    # loop: the eval driver, the exec child and every test build one without saying so, and
    # the built-in loop is what they run. `AgentHost` routes on this value (`drive_external` vs
    # the native LangGraph graph), and a harness switch drops the old runtime before the new
    # one starts, so one row never runs two engines.
    # meiva:link base/agents/docs/harness/harness.md
    harness: Harness = Harness.MEIVA

    # meiva:note
    # The live session an external harness runs this turn in. The host attaches it to the
    # runtime it caches, so it lives and dies with that runtime; a run on the built-in loop
    # carries none and never asks for one. `require_harness_bridge` fails instead of
    # falling back, because a missing engine is a wiring defect, not a mode.
    # meiva:link agent/graph/docs/harness-turn.md
    harness_bridge: TurnEngine | None = None

    clients: ClientSet = field(default_factory=ClientSet)
    """The connections this run's process holds. Built on first use; the owner of the context
    (the exec child, a launched script, an attachment, the host) closes them."""

    sdk_calls: SdkCallTally | None = None
    """This execution's unsampled public-call tally. Never serialized into requests or state."""

    # meiva:note
    # A child rebuilds its write sequence from the original execution identity on replay.
    operation_ids: OperationIds | None = None

    sdk_capture: ContextCaptureOwner | None = None
    """This exclusive attachment's capture owner; calls retain independent admissions."""

    # meiva:note
    # Outside a replayable execution, each call starts a fresh write.
    def sdk_operation_uid(self) -> str:
        if self.operation_ids is not None:
            return str(self.operation_ids.next_uid())
        return str(new_uuid(self.require_rng()))

    @property
    def sql(self) -> LazyConnection:
        """The cluster database as one autocommit connection."""
        return self.clients.sql

    @property
    def redis(self) -> LazyConnection:
        """The cluster Redis client."""
        return self.clients.redis

    @property
    def gateway(self) -> httpx.Client:
        """The HTTP client for the gateway API."""
        return self.clients.gateway

    # meiva:note
    # The external-harness session this run submits its turn to. A missing engine is a
    # wiring defect — the run says it is on another harness and carries no way to reach
    # it — so it raises rather than falling back to the built-in loop.
    # meiva:link agent/graph/docs/harness-turn.md
    def require_harness_bridge(self) -> TurnEngine:
        if self.harness_bridge is None:
            raise RuntimeError(
                "this MeivaContext carries no harness engine (ctx.harness_bridge is None)"
            )
        return self.harness_bridge

    def require_identity(self) -> AgentIdentity:
        """The identity of this run; a context built without one fails here."""
        if self.identity is None:
            raise RuntimeError("this MeivaContext carries no AgentIdentity (ctx.identity is None)")
        return self.identity

    def describe(self) -> dict[str, object]:
        """The serializable, non-secret description an exec request envelope carries."""
        return {
            "identity": self.require_identity().describe(),
            "gateway_url": self.clients.gateway_url,
        }

    @classmethod
    def from_description(
        cls,
        description: Mapping[str, object],
        *,
        clients: ClientSet,
        machine: MachineIdentityReader,
        environ: Mapping[str, str],
        original_incarnation: RuntimeIncarnation | None = None,
    ) -> Self:
        """Rebuild identity with clients and original admission supplied by the child's root."""
        identity = description["identity"]
        if not is_object_dict(identity):
            raise TypeError(f"context description identity must be an object: {identity!r}")
        return cls(
            identity=AgentIdentity.from_description(identity),
            original_incarnation=original_incarnation,
            clients=clients,
            machine=machine,
            environ=environ,
        )

    def plugin_registry(self) -> ExtensionRegistry:
        """What the plugins contribute; an empty registry when this run loaded none."""
        from base.packages.plugins.extensions import EMPTY

        return EMPTY if self.extensions is None else self.extensions

    turn_progress: TurnProgress = field(default_factory=TurnProgress)
    """The turn-progress clock: graph nodes and the LLM stream mark activity on it, the host's
    stall guard, dispatcher and heartbeat read it."""

    host_exiting: Callable[[], bool] = lambda: False

    def require_db(self) -> Database:
        """The cluster database handle; a context built without one fails here."""
        if self.db is None:
            raise RuntimeError("this MeivaContext carries no Database (ctx.db is None)")
        return self.db

    def require_bus(self) -> EventBus:
        """The cluster event bus handle; a context built without one fails here."""
        if self.bus is not None:
            return self.bus
        if self.bus_factory is None:
            raise RuntimeError(
                "this MeivaContext carries no EventBus (ctx.bus and ctx.bus_factory are None)"
            )
        return self.bus_factory()

    def require_agent(self) -> AgentSlices:
        """The agent's slices; a graph run built without them fails here, not on first read."""
        if self.agent is None:
            raise RuntimeError("this MeivaContext carries no AgentSlices (ctx.agent is None)")
        return self.agent

    def require_commands(self) -> CommandCatalog:
        """The composer command catalog; a claim run built without one fails explicitly."""
        if self.commands is None:
            raise RuntimeError("this MeivaContext carries no CommandCatalog (ctx.commands is None)")
        return self.commands

    # meiva:note
    # The process-held provider keys; a run without them fails explicitly.
    def require_provider_keys(self) -> ProviderKeys:
        if self.provider_keys is None:
            raise RuntimeError(
                "this MeivaContext carries no ProviderKeys (ctx.provider_keys is None)"
            )
        return self.provider_keys

    def require_catalog(self) -> ModelCatalog:
        """The process-owned provider catalog; a run without one fails explicitly."""
        if self.catalog is None:
            raise RuntimeError("this MeivaContext carries no ModelCatalog (ctx.catalog is None)")
        return self.catalog

    # meiva:note
    # Every field appears once, printed by `_printed_value`: what this run holds, not what its
    # handles contain. Printing the context is routine (a debug line, `meiva.help(context)`) and
    # the generated dataclass repr put the whole process environment in every such line.
    def __repr__(self) -> str:
        named = {f.name for f in fields(self)}
        held = ", ".join(
            f"{name}={_printed_value(value)}"
            for name, value in object_mapping(vars(self)).items()
            if name in named
        )
        return f"MeivaContext({held})"
