# meiva:note
# Skill Recall and Memory Recall for one input: which inputs trigger them, the conversation both
# judge, and the notes they add. The two run concurrently and each fails to "no note", so a slow or
# unreachable provider delays an input by at most its deadline. Any other failure means no notes for
# this input: Recall never blocks it.
# meiva:link meiva_meta_harness/docs/agents/harness/recall.md
from __future__ import annotations

import asyncio
import random
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime

import httpx

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import note
from base.agents.prompt.recall.query import QUERY_MESSAGES
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.harness.values import NoteTag
from base.host.env.agent_slices import SkillRecall
from base.lm.usage.recording import CallRecorder
from base.log import logger
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

from ..host_local import HarnessTurn, HostLocalWrites, inbound_content
from ..provider.prompt_settings import AgentProfile
from ..settlement.model_calls import book_reported_calls
from .judge import judge_for
from .memory_recall import recall_memory
from .recall_breaker import RecallBreaker
from .recall_record import NOTHING_OFFERED, RecallOffer
from .skill_recall import recall_skills

# meiva:note
# Inputs a person wrote, now or when they set up a schedule. A peer message also triggers Recall, by
# its own threshold. Every other kind reports something: it triggers nothing, and a report batched with
# a message is left out of what is judged.
_FROM_A_PERSON = frozenset({InboxKind.USER, InboxKind.QUESTION_ANSWER, InboxKind.SCHEDULE})
_DIALOGUE = _FROM_A_PERSON | {InboxKind.PEER}


def _offers_skills(settings: SkillRecall, *, person: bool) -> bool:
    return settings.skill_recall_enabled and (person or settings.skill_recall_peer_messages)


def _rendered(
    found: Mapping[NoteTag, tuple[str, RecallOffer] | None], now: datetime, inputs: TimestampPolicy
) -> RecallOffer:
    offered = NOTHING_OFFERED
    for tag, result in found.items():
        if result is not None:
            text, names = result
            rendered = note(text, tag, now=now, inputs=inputs).text
            offered |= replace(names, notes=(rendered,))
    return offered


async def _nothing() -> None:
    return None


@dataclass(frozen=True, slots=True)
class InputRecall:
    writes: HostLocalWrites
    rng: random.Random
    transport: httpx.AsyncBaseTransport | None = None

    async def offer(
        self,
        turn: HarnessTurn,
        config: AgentProfile,
        seen: RecallOffer,
        *,
        now: datetime,
        inputs: TimestampPolicy,
        breaker: RecallBreaker,
    ) -> RecallOffer:
        """The recall notes for `turn`, leaving out what this window has `seen`."""
        try:
            return await self._ask(turn, config, seen, now=now, inputs=inputs, breaker=breaker)
        except Exception as error:
            logger.opt(exception=error).warning("[recall] skip: {}", type(error).__name__)
            return NOTHING_OFFERED

    async def _ask(
        self,
        turn: HarnessTurn,
        config: AgentProfile,
        seen: RecallOffer,
        *,
        now: datetime,
        inputs: TimestampPolicy,
        breaker: RecallBreaker,
    ) -> RecallOffer:
        messages = [fact for fact in turn.members if fact.kind in _DIALOGUE]
        if not messages:
            return NOTHING_OFFERED
        person = any(fact.kind in _FROM_A_PERSON for fact in messages)
        slices = config.settings.slices
        judge = None
        calls: list[CallUsage] = []
        if _offers_skills(slices.skill_recall, person=person):
            recorder = CallRecorder(calls.append, self.rng)
            judge = await asyncio.to_thread(
                judge_for, config, turn.agent, self.transport, now, recorder
            )
        memory = turn.hosted_context if slices.memory.passive_memory_recall_enabled else None
        if judge is None and memory is None:
            return NOTHING_OFFERED
        earlier, answered = await asyncio.to_thread(self._earlier, turn)
        latest = "\n\n".join(inbound_content(fact) for fact in messages)
        conversation = (*earlier, latest)
        try:
            skills, passages = await asyncio.gather(
                _nothing()
                if judge is None
                else recall_skills(
                    conversation,
                    latest,
                    config=config,
                    judge=judge,
                    seen=seen,
                    peer=not person,
                    gated=not person and (answered or bool(seen.skills)),
                ),
                _nothing()
                if memory is None
                else recall_memory(
                    conversation,
                    memory=memory,
                    settings=slices.memory,
                    seen=seen,
                    breaker=breaker,
                ),
            )
        finally:
            await book_reported_calls(self.writes, turn.agent, calls)
        return _rendered({NoteTag.SKILL_RECALL: skills, NoteTag.MEMORY: passages}, now, inputs)

    def _earlier(self, turn: HarnessTurn) -> tuple[tuple[str, ...], bool]:
        """The dialogue before this input, oldest first, and whether the Agent has answered in it."""
        with self.writes.local_turn_transaction(turn.agent, write=False) as (conn, _):
            items = TimelineStoreV4().recent_conversation(
                conn,
                limit=QUERY_MESSAGES - 1,
                exclude_inbox=[fact.receipt.inbox_id for fact in turn.members],
            )
        return (
            tuple(item.payload for item in reversed(items)),
            any(item.kind is TimelineItemKind.ASSISTANT_MESSAGE for item in items),
        )
