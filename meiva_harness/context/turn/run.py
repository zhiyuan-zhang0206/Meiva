"""Turn-scoped inputs for the Meiva Harness graph."""

from __future__ import annotations

import enum
import random
from collections.abc import Awaitable, Callable, Sequence, Sized
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Protocol
from uuid import UUID

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    ToolMessage,
)

from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.model.operations import ModelFacts
from base.api_contracts.harness.values import OpenQuestion
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.clock import Clock
from base.host.boundary.untyped import object_mapping
from base.host.env.agent_slices import AgentSlices
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.packages.composer_commands import CommandCatalog
from base.paths import agent_workspace_path

from ..extensions import EMPTY, ExtensionRegistry
from .progress import TurnProgress
from .resources import HostedTurnResources, MeivaHarnessTurn


# Render graph handles and launch values without logging credentials.
def _printed_value(value: object) -> str:
    if value is None:
        return "None"
    if isinstance(value, Sized) and not isinstance(value, str | bytes):
        return f"<{len(value)} entries>"
    if isinstance(value, (bool, int, float, enum.Enum, Path)):
        return repr(value)
    return f"<{type(value).__name__}>"


class ClaimInbox(Protocol):
    def __call__(self, *, ending: bool) -> Awaitable[list[ClaimedInbound]]:
        """Take what arrived; `ending` says the turn ends here unless a message continues it."""
        ...


@dataclass(frozen=True, slots=True)
class MeivaHarnessHostPrompt:
    open_questions: Callable[[], Awaitable[Sequence[OpenQuestion]]]


@dataclass(frozen=True)
class HarnessContext:
    """Dependencies supplied to one Harness graph run."""

    # ── handles (host-built; all Optional so the eval driver and tests can build a
    # context with just the ones their path touches) ──

    llm: BaseChatModel | None = None
    """LLM provider (Anthropic / DeepSeek / etc). Required by graph runtime
    (llm_node + claim node's compact path); graph entry points assert
    non-None at function start."""

    observe_preview: Callable[[str, AIMessageChunk], None] | None = field(
        default=None, kw_only=True, repr=False
    )
    observe_message: Callable[[str, AIMessage | ToolMessage], Awaitable[None]] | None = field(
        default=None, kw_only=True, repr=False
    )
    """Optional live graph message observer for the resident Meiva Harness stream."""

    observe_context: Callable[[Sequence[BaseMessage]], Awaitable[None]] | None = field(
        default=None, kw_only=True, repr=False
    )
    """Optional observer of the messages each model call is about to read."""

    observe_compaction: Callable[[], None] | None = field(default=None, kw_only=True, repr=False)
    """Optional observer of a compaction inside a running turn."""

    catalog: ModelFacts | None = None
    """Provider facts built and retained by this run's process composition root."""

    @property
    def meiva_harness_turn(self) -> MeivaHarnessTurn | None:
        return (
            self.hosted_resources.meiva_harness_turn if self.hosted_resources is not None else None
        )

    clock_factory: Callable[[], Clock] | None = None
    """Build the current clock from this process owner's configuration at each use."""

    def require_clock(self) -> Clock:
        """Read the process owner's current clock; a partial context fails at first use."""
        if self.clock_factory is None:
            raise RuntimeError("this HarnessContext carries no clock factory")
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
    # Read the user home the root recorded; a partial context fails at first use, with no fallback
    # to the process's own home.
    def require_user_home(self) -> Path:
        if self.user_home is None:
            raise RuntimeError("this HarnessContext carries no user home")
        return self.user_home

    # meiva:note
    # Read the Meiva home the root recorded; a partial context fails at first use, with no
    # fallback to resolving the home from the environment.
    def require_meiva_home(self) -> Path:
        if self.meiva_home is None:
            raise RuntimeError("this HarnessContext carries no Meiva home")
        return self.meiva_home

    # meiva:note
    # Read the random source the root recorded; a partial context fails at first use, with no
    # fallback to a generator of its own.
    def require_rng(self) -> random.Random:
        if self.rng is None:
            raise RuntimeError("this HarnessContext carries no random generator")
        return self.rng

    # meiva:note
    # The message-timestamp policy of the unit of work that asks: this owner's clock and the
    # agent's `general.message_timestamps`, read once.
    def timestamp_policy(self) -> TimestampPolicy:
        enabled = self.require_agent().read("general", "message_timestamps")
        if not enabled and self.clock_factory is None:
            return TimestampPolicy.off()
        return TimestampPolicy.from_clock(self.require_clock(), timestamps_enabled=enabled)

    agent: AgentSlices | None = None
    """This agent's per-turn configuration, resolved by the host when the turn starts."""

    extensions: ExtensionRegistry | None = None
    """What the built-in features contribute (prompt sections, context notes), as the host composed
    it. None for the eval driver and tests that run no features (`feature_registry`)."""

    commands: CommandCatalog | None = None
    """The composer commands the host serves (`/name` templates and skill-as-commands). The host
    ownership path supplies it when it claims chat inbounds."""

    identity: AgentIdentity | None = None
    """Identity registered by the host for this turn."""

    original_incarnation: RuntimeIncarnation | None = None
    """The exact admission this run received; never refreshed from a replacement row."""

    claim_meiva_harness_inbox: ClaimInbox | None = None
    meiva_harness_host_prompt: MeivaHarnessHostPrompt | None = None

    def builds_standing_context(self) -> bool:
        if self.meiva_harness_host_prompt is None:
            if self.claim_meiva_harness_inbox is not None:
                raise RuntimeError("Meiva Harness host graph requires standing context")
            return False
        if self.claim_meiva_harness_inbox is None:
            raise RuntimeError("Meiva Harness host standing context requires an inbox")
        return True

    def require_agent_id(self) -> UUID:
        """The UUID of the agent this run acts as."""
        agent_id = self.require_identity().agent_id
        if agent_id is None:
            raise RuntimeError("this HarnessContext acts as no agent")
        return agent_id

    def agent_workspace(self) -> Path:
        """The canonical workspace of this run's Agent."""
        return agent_workspace_path(self.require_meiva_home(), self.require_agent_id())

    hosted_resources: HostedTurnResources | None = None
    """The actual turn's domains and late completions, shared by copied contexts."""

    harness: Harness = Harness.MEIVA

    def require_identity(self) -> AgentIdentity:
        """The identity of this run; a context built without one fails here."""
        if self.identity is None:
            raise RuntimeError(
                "this HarnessContext carries no AgentIdentity (ctx.identity is None)"
            )
        return self.identity

    def feature_registry(self) -> ExtensionRegistry:
        """What the built-in features contribute; an empty registry when this run loaded none."""
        return EMPTY if self.extensions is None else self.extensions

    turn_progress: TurnProgress = field(default_factory=TurnProgress)
    """The turn-progress clock: graph nodes and the LLM stream mark activity on it, the host's
    stall guard, dispatcher and heartbeat read it."""

    host_exiting: Callable[[], bool] = lambda: False

    def require_agent(self) -> AgentSlices:
        """The agent's slices; a graph run built without them fails here, not on first read."""
        if self.agent is None:
            raise RuntimeError("this HarnessContext carries no AgentSlices (ctx.agent is None)")
        return self.agent

    def require_commands(self) -> CommandCatalog:
        """The composer command catalog; a claim run built without one fails explicitly."""
        if self.commands is None:
            raise RuntimeError(
                "this HarnessContext carries no CommandCatalog (ctx.commands is None)"
            )
        return self.commands

    def require_catalog(self) -> ModelFacts:
        """The process-owned provider catalog; a run without one fails explicitly."""
        if self.catalog is None:
            raise RuntimeError("this HarnessContext carries no ModelFacts (ctx.catalog is None)")
        return self.catalog

    def __repr__(self) -> str:
        named = {f.name for f in fields(self)}
        held = ", ".join(
            f"{name}={_printed_value(value)}"
            for name, value in object_mapping(vars(self)).items()
            if name in named
        )
        return f"HarnessContext({held})"
