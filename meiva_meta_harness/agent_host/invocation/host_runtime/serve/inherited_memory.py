# meiva:note
# The Host's reader of the inherited memory above an Agent, across the Hosts that hold its
# ancestors. A context window asks once when it opens (`ancestors_of`); the Host remembers what
# that window got in memory, keyed by Agent, and asks again in the background at the start of each
# turn while some ancestor was unreadable, adding one notice with the memory that arrived. A Host
# restart forgets the record: the window already names what it missed, and a later window asks
# again. Every notice is quiet: an idle Agent shows it at once and reads it with its next turn.
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from uuid import UUID

from base.agents.prompt.profile import display_path
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.host.ancestor_wire import (
    ANCESTOR_BODY_CHARS_MAX,
    ANCESTOR_CHAIN_DEADLINE_S,
    ANCESTOR_LEVELS_MAX,
    AncestorLayer,
)
from base.host.env.agent_slices import AgentSlices
from meiva_meta_harness.agent_host.invocation.composer.memory_notes import inherited_text
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.hosted_memory import (
    AncestorChain,
    AncestorWalker,
    UnreadableAncestor,
    first_unreadable,
)
from meiva_meta_harness.agent_host.invocation.provider.prompt_settings import AgentProfile
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD

_log = logging.getLogger(__name__)
_NOTICE_PRINCIPAL = OriginPrincipal("system")
_UNBOUNDED_BODY_CHARS = ANCESTOR_BODY_CHARS_MAX


@dataclass(frozen=True, slots=True)
class WindowInheritance:
    """What one Agent's context was last told about its ancestors' memory."""

    delivered: frozenset[UUID]
    """The ancestor layers the last window note or nest notice named."""
    missing: UnreadableAncestor | None
    """The ancestor whose memory was not read; None when the ancestor memory was complete."""


@dataclass(frozen=True, slots=True)
class NestPreview:
    """The inherited memory a nesting puts in force, read before the nesting is written."""

    chain: AncestorChain
    text: str | None
    read: bool
    """Whether the ancestors were asked; false when the nesting has no depth or no parent."""


@dataclass(frozen=True, slots=True)
class _View:
    """One Agent's inheritance settings and how its paths are shown."""

    slices: AgentSlices
    shown: Callable[[Path], str]
    depth: int
    body_chars: int


def _layer_name(layer: AncestorLayer) -> str:
    alias = "" if layer.alias is None else f"#{layer.alias} "
    label = "" if layer.label is None else f" ({layer.label})"
    return f"{alias}{layer.uuid}{label} on Host {layer.host}"


def _missing_sentence(missing: UnreadableAncestor) -> str:
    where = "" if missing.host is None else f" on Host {missing.host}"
    return (
        f"Ancestor {missing.uuid}{where} did not answer, so its memory was not read this time. "
        "The Host asks again at the start of every turn and delivers that memory in a notice as "
        "soon as it can be read."
    )


@dataclass(slots=True)
class InheritedMemory:
    """The Host's one reader of the inherited memory above an Agent."""

    walker: AncestorWalker
    profile: Callable[[UUID], AgentProfile | None]
    writes: HostLocalWrites
    mint: Callable[[], str]
    deadline_s: float = ANCESTOR_CHAIN_DEADLINE_S
    windows: dict[UUID, WindowInheritance] = field(default_factory=dict)
    retrying: set[UUID] = field(default_factory=set)
    """The Agents whose missed ancestor memory a background retry is asking for."""
    tasks: set[asyncio.Task[None]] = field(default_factory=set)
    """The background retries, kept until they finish so nothing collects them."""

    def _view(self, agent: UUID) -> _View:
        """An Agent's inheritance settings; one without a profile, such as a bridged session,
        reads the defaults and shows its paths as they are."""
        profile = self.profile(agent)
        slices = AgentSlices.resolve() if profile is None else profile.settings.slices
        shown: Callable[[Path], str] = (
            str
            if profile is None
            else partial(display_path, home=profile.user_home, harness=profile.harness)
        )
        block_chars = slices.read("agent", "memory_inherit_max_block_chars")
        return _View(
            slices=slices,
            shown=shown,
            depth=slices.memory.memory_inherit_depth,
            body_chars=block_chars if block_chars > 0 else _UNBOUNDED_BODY_CHARS,
        )

    async def _ancestors(self, agent: UUID, view: _View) -> AncestorChain:
        """The ancestors of `agent` within its depth, without `agent` itself."""
        if view.depth <= 0:
            return AncestorChain()
        chain = await self.walker.chain(
            agent,
            levels=min(view.depth + 1, ANCESTOR_LEVELS_MAX),
            max_body_chars=view.body_chars,
            deadline_s=self.deadline_s,
        )
        return AncestorChain(chain.layers[1:], chain.unreadable)

    def _remember(
        self, agent: UUID, chain: AncestorChain, delivered: frozenset[UUID] = frozenset()
    ) -> None:
        self.windows[agent] = WindowInheritance(
            delivered.union(layer.uuid for layer in chain.layers), first_unreadable(chain)
        )

    # meiva:note
    # The ancestors of `agent` for a context window that is opening, and the record of what that
    # window was given, so a later turn knows whether the window missed an ancestor's memory.
    async def ancestors_of(self, agent: UUID) -> AncestorChain:
        # The window before this one is over, and so is a retry that still asks for it.
        _ = self.windows.pop(agent, None)
        chain = await self._ancestors(agent, self._view(agent))
        if agent in self.windows:
            # A nesting wrote a later record while this walk was away; that record stands.
            return AncestorChain()
        self._remember(agent, chain)
        missing = first_unreadable(chain)
        if missing is not None and missing.uuid == agent:
            # The Agent's own Host gave no answer: there is no ancestor to name yet.
            return AncestorChain()
        return chain

    # meiva:note
    # Ask again at the start of a turn for the ancestor memory the window missed. When some
    # arrives, add one notice with the layers that arrived since the window; True when it did.
    async def fill_turn(self, agent: UUID) -> bool:
        window = self.windows.get(agent)
        if window is None or window.missing is None:
            return False
        view = self._view(agent)
        chain = await self._ancestors(agent, view)
        if self.windows.get(agent) is not window:
            # A nesting or a new window wrote a later record while this walk was away.
            return False
        arrived = tuple(layer for layer in chain.layers if layer.uuid not in window.delivered)
        text = inherited_text(arrived, view.slices, shown=view.shown) if arrived else None
        if text is not None:
            content = (
                "Inherited memory that could not be read when this context window opened is "
                f"available now.\n\n{text}"
            )
            _ = await asyncio.to_thread(self._notice, agent, content)
        # Only now: a notice that could not be stored is owed at the next turn.
        if self.windows.get(agent) is window:
            self._remember(agent, chain, window.delivered)
        return text is not None

    # meiva:note
    # At the start of a turn, ask in the background for the ancestor memory the window missed, one
    # retry at a time: a Host that does not answer never holds up the turn that is starting.
    def request_fill(self, agent: UUID) -> None:
        window = self.windows.get(agent)
        if window is None or window.missing is None or agent in self.retrying:
            return
        self.retrying.add(agent)
        task = asyncio.get_running_loop().create_task(self._fill(agent))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _fill(self, agent: UUID) -> None:
        try:
            _ = await self.fill_turn(agent)
        except Exception:
            _log.warning("Inherited memory retry failed for agent %s", agent, exc_info=True)
        finally:
            self.retrying.discard(agent)

    # meiva:note
    # The inherited memory that applies once `agent` is nested under `parent` (its birth parent
    # when the user takes its nesting off), read before the nesting is written so a Host that does
    # not answer delays the nest by the deadline and no more.
    async def nest_preview(self, agent: UUID, parent: UUID | None) -> NestPreview:
        view = self._view(agent)
        if parent is None or view.depth <= 0:
            return NestPreview(AncestorChain(), None, read=False)
        chain = await self.walker.chain(
            parent,
            levels=min(view.depth, ANCESTOR_LEVELS_MAX),
            max_body_chars=view.body_chars,
            deadline_s=self.deadline_s,
        )
        text = None
        if chain.layers:
            text = inherited_text(chain.layers[: view.depth], view.slices, shown=view.shown)
        return NestPreview(chain, text, read=True)

    # meiva:note
    # Give the Agent its system notice of the nesting the user just wrote, and record the window
    # as holding that memory: an unreadable parent stays recorded as missing for later turns. An
    # Agent that is not active on this Host keeps the nesting and gets no notice.
    def record_nest(
        self,
        agent: UUID,
        *,
        nested_under: UUID | None,
        parent: UUID | None,
        preview: NestPreview,
    ) -> bool:
        hosted = self.writes.read_hosted((agent,)).get(agent)
        if hosted is None or not hosted.active:
            return False
        content = self._nest_notice(nested_under, parent, preview)
        inserted = self._notice(agent, content)
        self._remember(agent, preview.chain)
        return inserted

    def _nest_notice(
        self, nested_under: UUID | None, parent: UUID | None, preview: NestPreview
    ) -> str:
        missing = first_unreadable(preview.chain)
        first = preview.chain.layers[0] if preview.chain.layers else None
        if nested_under is not None:
            who = _layer_name(first) if first is not None else str(nested_under)
            opening = f"The user nested you under {who}."
        elif parent is None:
            opening = "The user took off your nesting. You have no parent now."
        else:
            who = _layer_name(first) if first is not None else str(parent)
            opening = (
                "The user took off your nesting. Your parent is now your birth parent "
                f"{who}; the inherited memory from the previous parent no longer applies."
            )
        if preview.text is not None:
            return f"{opening}\n\n{preview.text}"
        if missing is not None:
            return f"{opening}\n\n{_missing_sentence(missing)}"
        if not preview.read:
            return opening
        return (
            f"{opening}\n\nYour ancestors share no memory in `memory/INHERIT.md` right now, so "
            "no inherited memory is added to your context."
        )

    def _notice(self, agent: UUID, content: str) -> bool:
        request = InboundRequest(
            agent=agent,
            principal=_NOTICE_PRINCIPAL,
            operation_key=OperationKey(f"ancestor-memory:{self.mint()}"),
            kind=InboxKind.SYSTEM_NOTICE,
            content=content,
            payload_json=QUIET_NOTICE_PAYLOAD,
        )
        return self.writes.store_notice(request).inserted


@dataclass(slots=True)
class InheritedMemoryLink:
    """The inherited-memory service, held for the delivery service composed before it."""

    service: InheritedMemory | None = None

    def request_fill(self, agent: UUID) -> None:
        if self.service is not None:
            self.service.request_fill(agent)
