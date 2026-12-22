import asyncio
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from uuid import UUID

from base.agents.messages.envelope import sender_class
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.capabilities import recall_candidates
from base.agents.prompt.profile import INPUT_PROFILES
from base.agents.prompt.recall.query import recall_query
from base.api_contracts.agent_contract import Harness

from .prompt.live import skill_view
from .recall.skill_recall import SkillRecall, peer_gate_passes, recall_skills
from .recall.skills import peer_gate_needed, retained_candidates
from .startup import ComposerSettings


def _can_recall(source: str, settings: ComposerSettings) -> bool:
    config = settings.slices.skill_recall
    origin = sender_class(source)
    if not config.skill_recall_enabled or not (
        origin == "user"
        or source.startswith("schedule:")
        or (origin == "agent" and config.skill_recall_peer_messages)
    ):
        return False
    decisions = settings.catalog.decisions
    if config.skill_recall_model not in decisions.models:
        return False
    provider = decisions.provider_of(config.skill_recall_model)
    return not provider.requires_key or settings.keys.present(provider.key_env)


async def external_skill_recall(
    text: str,
    source: str,
    *,
    history: tuple[str, ...],
    prompted: set[str],
    agent_id: UUID | None,
    harness: Harness,
    settings: ComposerSettings,
    home: Path,
    environ: Mapping[str, str],
    now: datetime,
    inputs: TimestampPolicy,
) -> SkillRecall | None:
    slices = settings.slices
    config = slices.skill_recall
    if not _can_recall(source, settings):
        return None
    peer = sender_class(source) == "agent"
    view = await asyncio.to_thread(skill_view, slices.prompt, home=home, environ=environ)
    candidates = retained_candidates(recall_candidates(view), prompted)
    if not candidates:
        return None
    if (
        peer
        and peer_gate_needed(has_recorded_skills=bool(prompted), has_assistant_reply=bool(history))
        and not await peer_gate_passes(
            text,
            agent=slices,
            catalog=settings.catalog,
            keys=settings.keys,
            agent_id=agent_id,
            now=lambda: now,
        )
    ):
        return None
    try:
        async with asyncio.timeout(config.skill_recall_deadline_seconds):
            recall = await recall_skills(
                (),
                candidates,
                query=recall_query(reversed((*history, text))),
                agent=slices,
                catalog=settings.catalog,
                keys=settings.keys,
                agent_id=agent_id,
                peer_turn=peer,
                created_at=now,
                inputs=inputs,
                profile=INPUT_PROFILES[harness],
            )
    except TimeoutError:
        return None
    return recall
