# meiva:note
# Skill recall: offer the skills that could plausibly help with the conversation's latest request.
#
# The standing `# Capabilities` index asks the agent to match every task against it by hand, and an
# index of dozens of skills is easy to skim past. Before a turn woken by a person's message, a
# schedule, or a work-bearing peer message, decision-model scoring evaluates every candidate skill
# against the recent conversation (in one request, or in parallel batches when candidates exceed
# `max_questions`) and the top matches are named in a system note.
#
# Recall-first policy (2026-11-18): an extra offered skill costs one summary line (~35 tokens) and
# the agent simply ignores an unhelpful match, whereas missing a relevant workflow, goal-contract,
# or verification playbook causes silent quality and process regressions. Both the question wording
# and the thresholds therefore favor recall over stingy filtering.
#
# One question per skill against the shared conversation state. When the model declares a
# `max_questions` cap smaller than the candidate list (for example Liquid AI's 128-question
# request cap against a ~145-skill catalog), candidates are split in deterministic order into
# batches of at most `max_questions` and scored concurrently via `asyncio.TaskGroup`, each batch
# recording its own `llm_usage` row, and all scores are merged before `pick_skills()` runs so no
# candidate is ever dropped. All batches are pre-checked against the model's token limits before
# any request is sent; if any batch exceeds them, `DecisionInputTooLargeError` is raised with
# zero HTTP requests, logged, and nothing is offered (the state is never truncated and partial
# subsets are never scored alone).
#
# A removable layer, like passive memory recall: a decision failure of any kind returns `None`
# and the turn goes on without the note.

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import NamedTuple

from langchain_core.messages import AnyMessage, HumanMessage

from agent.graph.prompt.capabilities import RecallCandidate, index_entry
from agent.graph.recall.conversation_query import build_conversation_query
from agent.messages import NoteTag, system_note_message
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.catalog.decide.types import (
    Decision,
    DecisionError,
    DecisionInputTooLargeError,
    YesNo,
)
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.decision.call import check_decision_size, decide
from base.log import logger

_LABEL = "skill-recall"

# What the decision model is shown as the state: this preamble, then the recent conversation
# (`build_conversation_query`). The model reads the last message as the request to judge.
STATE_PREAMBLE = (
    "Recent conversation of an AI agent (oldest first; the last message is the latest "
    "request or trigger):\n\n"
)

# meiva:note
# The recall-first question, asked once per skill. `{identifier}` and `{description}` are the
# skill's display identifier and its index-line description; the note the agent reads spells the
# loadable path and `SKILL.md` file path instead (`render_note`).
QUESTION_TEMPLATE = (
    "Skill `meiva.skills.{identifier}` -- {description}\n\n"
    "Could loading this skill help the agent handle, scope, execute, or verify the "
    "latest request in the conversation?"
)
TRUE_IF = (
    "Yes: the skill's domain playbook, workflow, goal-contract guidance, or verification "
    "method is plausibly relevant to scoping, executing, or checking this request (prefer "
    "recalling a potentially helpful skill over missing it)."
)
FALSE_IF = (
    "No: the skill is clearly unrelated to the request's domain and work shape (for example "
    "a pure status acknowledgement, casual chat, or an unrelated integration)."
)

# Agent-visible framing. Observational, no implementation detail (obeys the SDK docstring
# discipline since the agent reads this text). It stays close to the drift note's framing
# because the lines below it are the same index lines.
_FRAMING = (
    "Skills that match the current conversation, offered automatically. The descriptions "
    "are summaries; read a skill's `SKILL.md` file at the path shown (or inspect sub-skills "
    "with `meiva.help(meiva.skills.<path>)`) before using the skill."
)


class SkillRecall(NamedTuple):
    """Result of a skill recall pass.

    note: the system-styled human message to inject.
    identifiers: the display identifiers of the skills it names -- the caller records these
        so the same skill is not offered again this context window.
    """

    note: HumanMessage
    identifiers: set[str]


def skill_questions(candidates: Sequence[RecallCandidate]) -> dict[str, YesNo]:
    """One calibrated yes/no question per candidate, keyed by the skill's display identifier."""
    return {
        c.identifier: YesNo(
            question=QUESTION_TEMPLATE.format(identifier=c.identifier, description=c.description),
            true_if=TRUE_IF,
            false_if=FALSE_IF,
        )
        for c in candidates
    }


def pick_skills(scores: Mapping[str, float], *, threshold: float, limit: int) -> list[str]:
    """The identifiers scoring at least `threshold`, best first, at most `limit`.

    The model's probabilities are coarse, so equal scores are common; they are ordered by
    identifier, which makes the choice deterministic."""
    qualified = [identifier for identifier, score in scores.items() if score >= threshold]
    qualified.sort(key=lambda identifier: (-scores[identifier], identifier))
    return qualified[:limit]


def render_note(
    candidates: Sequence[RecallCandidate],
    *,
    inputs: TimestampPolicy,
    created_at: datetime,
) -> HumanMessage:
    """The system-styled note naming `candidates`, one index line each."""
    lines = [index_entry(c.target, c.description, skill_md=c.skill_md or None) for c in candidates]
    return system_note_message(
        content=f"{_FRAMING}\n\n" + "\n".join(lines),
        tag=NoteTag.SKILL_RECALL,
        picked_up_at=created_at,
        created_at=created_at,
        inputs=inputs,
    )


def _candidate_batches(
    candidates: Sequence[RecallCandidate], max_questions: int | None
) -> list[Sequence[RecallCandidate]]:
    if max_questions is None or len(candidates) <= max_questions:
        return [candidates]
    return [
        candidates[start : start + max_questions]
        for start in range(0, len(candidates), max_questions)
    ]


def _first_decision_error(group: ExceptionGroup[DecisionError]) -> DecisionError:
    first = group.exceptions[0]
    while isinstance(first, ExceptionGroup):
        first = first.exceptions[0]
    return first


async def _score_batches(
    batches: Sequence[Sequence[RecallCandidate]],
    *,
    model: str,
    state: str,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    agent_id: int,
    timeout: float,
    created_at: datetime,
) -> dict[str, Decision]:
    batch_questions = [skill_questions(batch) for batch in batches]
    spec = catalog.decision_models.get(model)
    if spec is not None:
        for questions in batch_questions:
            check_decision_size(model, spec, state, questions)

    async def score_batch(questions: Mapping[str, YesNo]) -> Mapping[str, Decision]:
        return await decide(
            model,
            state,
            questions,
            catalog=catalog,
            keys=keys,
            usage_kind="skill_recall",
            for_agent_id=agent_id,
            timeout=timeout,
            now=lambda: created_at,
        )

    if len(batch_questions) == 1:
        return dict(await score_batch(batch_questions[0]))
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(score_batch(questions)) for questions in batch_questions]
    except ExceptionGroup as failures:
        decision_errors, other_errors = failures.split(DecisionError)
        if other_errors is not None or decision_errors is None:
            raise
        first = _first_decision_error(decision_errors)
        raise first from first.__cause__
    merged: dict[str, Decision] = {}
    for task in tasks:
        merged.update(task.result())
    return merged


async def recall_skills(
    messages: Sequence[AnyMessage],
    candidates: Sequence[RecallCandidate],
    *,
    inputs: TimestampPolicy,
    agent: AgentSlices,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    agent_id: int,
    created_at: datetime,
    peer_turn: bool = False,
) -> SkillRecall | None:
    """Score `candidates` against the recent conversation and render the best matches as a
    note to inject, or `None` when there is nothing to offer.

    `None` when: the conversation yields no query, there are no candidates, no candidate
    reaches the threshold, or the decision call failed. A failure is logged, never raised: the
    caller is a before_llm hook, so an exception here would end the agent process rather than
    just the recall. The caller applies the deadline and has already removed the skills that
    must not be offered (read, offered, preloaded)."""
    settings = agent.skill_recall
    query = build_conversation_query(messages)
    if not query or not candidates:
        return None
    by_identifier = {c.identifier: c for c in candidates}
    spec = catalog.decision_models.get(settings.skill_recall_model)
    batches = _candidate_batches(candidates, spec.max_questions if spec is not None else None)
    try:
        decisions = await _score_batches(
            batches,
            model=settings.skill_recall_model,
            state=STATE_PREAMBLE + query,
            catalog=catalog,
            keys=keys,
            agent_id=agent_id,
            timeout=settings.skill_recall_deadline_seconds,
            created_at=created_at,
        )
    except DecisionInputTooLargeError as exc:
        # Not a transient failure: this agent's catalog does not fit one request, so recall
        # stays off for it until the catalog shrinks or the model's limit grows.
        logger.warning(
            "[{label}] {body}",
            label=_LABEL,
            body=f"skip: {len(candidates)} candidate skills do not fit one request ({exc})",
            event="skill_recall",
            agent_id=agent_id,
        )
        return None
    except DecisionError as exc:
        logger.warning(
            "[{label}] {body}",
            label=_LABEL,
            body=f"skip: decision call failed ({type(exc).__name__}: {exc})",
            event="skill_recall",
            agent_id=agent_id,
        )
        return None
    scores = {identifier: d.probability("true") for identifier, d in decisions.items()}
    threshold = (
        settings.skill_recall_peer_threshold if peer_turn else settings.skill_recall_threshold
    )
    picked = pick_skills(scores, threshold=threshold, limit=settings.skill_recall_max)
    batch_note = f" across {len(batches)} batches" if len(batches) > 1 else ""
    logger.info(
        "[{label}] {body}",
        label=_LABEL,
        body=f"scored {len(candidates)} skills{batch_note}, offering {picked or 'none'}",
        event="skill_recall",
        agent_id=agent_id,
        candidates=len(candidates),
        offered=picked,
    )
    if not picked:
        return None
    return SkillRecall(
        note=render_note(
            [by_identifier[identifier] for identifier in picked],
            created_at=created_at,
            inputs=inputs,
        ),
        identifiers=set(picked),
    )


# meiva:note
# A peer-woken turn is scored only when this single-question gate passes: the message must ask
# for work rather than merely reporting status or acknowledging receipt. Uncertain answers pass,
# because a missed offer costs a redo while an extra offer costs one line. Delegated briefs that
# include steps or acceptance criteria still pass so workers receive workflow and verification
# skills (the former second question `method_given` cut recall from 96% to 78.3% on the 999-message
# benchmark and was removed). The gate reads one message, never the conversation.
# meiva:link agent/graph/docs/skill-recall.md
PEER_GATE_PREAMBLE = "One message another agent sent to this agent:\n\n"

PEER_GATE_WORK = YesNo(
    question=(
        "Does this message ask the recipient to do a concrete piece of work -- a new task, "
        "a fix, a review, an investigation, a delivery or a decision?"
    ),
    true_if="Yes: the message asks the recipient to act or decide.",
    false_if="No: the message only reports status, acknowledges, confirms, notifies or chats.",
)


# meiva:note
# `True` when the message may ask for work or when the gate call fails/times out (fail-open under
# recall-first policy: prefer scoring the skill catalog over silently missing a skill due to a
# transient gate error or timeout); `False` only for an empty message or a clear
# status/acknowledgement message scoring at or below `skill_recall_peer_gate_work_floor`.
#
# Every decided gate logs one `skill_recall` event with `stage="peer_gate"`, its `outcome`
# (`passed` / `skipped` / `failed`) and `latency_ms`; a pass or skip adds the `work` probability,
# a failure the `reason` (the innermost exception class, e.g. `ReadTimeout` or `TimeoutError`)
# and stays at warning.
# meiva:link agent/graph/docs/skill-recall.md
async def peer_gate_passes(
    text: str,
    *,
    agent: AgentSlices,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    agent_id: int,
    now: Callable[[], datetime],
) -> bool:
    settings = agent.skill_recall
    stripped = text.strip()
    if not stripped:
        return False
    started = now()
    try:
        decisions = await asyncio.wait_for(
            decide(
                settings.skill_recall_model,
                PEER_GATE_PREAMBLE + stripped[: settings.skill_recall_peer_gate_max_chars],
                {"work": PEER_GATE_WORK},
                catalog=catalog,
                keys=keys,
                usage_kind="skill_recall_peer_gate",
                for_agent_id=agent_id,
                timeout=settings.skill_recall_peer_gate_deadline_seconds,
                now=now,
            ),
            timeout=settings.skill_recall_peer_gate_deadline_seconds,
        )
    except (DecisionError, TimeoutError) as exc:
        reason = (
            "TimeoutError" if isinstance(exc, TimeoutError) else type(exc.__cause__ or exc).__name__
        )
        logger.warning(
            "[{label}] {body}",
            label=_LABEL,
            body=f"peer gate failed, failing open to skill recall ({type(exc).__name__}: {exc})",
            event="skill_recall",
            agent_id=agent_id,
            stage="peer_gate",
            outcome="failed",
            latency_ms=_elapsed_ms(started, now()),
            reason=reason,
        )
        return True
    work = decisions["work"].probability("true")
    passed = work > settings.skill_recall_peer_gate_work_floor
    logger.info(
        "[{label}] {body}",
        label=_LABEL,
        body=f"peer gate {'passes' if passed else 'skips'} (work={work:.2f})",
        event="skill_recall",
        agent_id=agent_id,
        stage="peer_gate",
        outcome="passed" if passed else "skipped",
        latency_ms=_elapsed_ms(started, now()),
        work=work,
    )
    return passed


# meiva:note
# Milliseconds between two readings of the caller's clock, as a float: a float payload field is
# exported as an OTLP histogram (an int would be a counter), which is what a latency needs.
def _elapsed_ms(started: datetime, ended: datetime) -> float:
    return round((ended - started).total_seconds() * 1000, 1)
