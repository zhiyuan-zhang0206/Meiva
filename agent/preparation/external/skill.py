# meiva:link agent/preparation/external/README.md

from pydantic import BaseModel, JsonValue, TypeAdapter

from agent.preparation.prompt.capabilities import recall_candidates
from agent.preparation.prompt.live import skill_view
from agent.preparation.recall.query import recall_query
from agent.preparation.recall.skill_questions import RecallCandidate
from agent.preparation.recall.skills import (
    SkillRecallInput,
    plan_skill_recall,
    prepare_skill_result,
)
from base.agents.context import MeivaContext
from base.api_contracts.preparation import (
    HookAttempt,
    HookCallPlan,
    HookPayload,
    HookState,
    HookUpdate,
    PreparationHook,
)
from base.host.env.agent_slices import SkillRecall
from base.lm.catalog.decide.types import DecisionError, YesNo
from base.lm.decision.call import check_decision_size, decide
from base.log import logger

from .model import TurnFacts

SKILL_RECALL = ("framework", "skill_recall")


class _Input(BaseModel):
    settings: SkillRecall
    isolated: bool
    direct_inbound: bool
    peer_message: str | None
    has_assistant_reply: bool
    query: str
    max_questions: int | None
    candidates: tuple[RecallCandidate, ...]


class _YesNoQuestion(BaseModel):
    id: str
    question: str
    true_if: str
    false_if: str


class _DecisionCall(BaseModel):
    model: str
    state: str
    questions: tuple[_YesNoQuestion, ...]
    timeout: float
    floor: float | None = None

    def questions_by_id(self) -> dict[str, YesNo]:
        return {
            question.id: YesNo(question.question, question.true_if, question.false_if)
            for question in self.questions
        }


def skill_facts(ctx: MeivaContext, turn: TurnFacts) -> HookPayload:
    agent = ctx.require_agent()
    catalog = ctx.require_catalog()
    model = catalog.decision_models.get(agent.skill_recall.skill_recall_model)
    candidates = (
        recall_candidates(
            skill_view(agent.prompt, home=ctx.require_meiva_home(), environ=ctx.require_environ())
        )
        if model is not None and (turn.direct_skill_inbound or turn.peer_message)
        else []
    )
    encoded = _Input(
        settings=agent.skill_recall,
        isolated=agent.sandbox.eval_isolation,
        direct_inbound=turn.direct_skill_inbound,
        peer_message=turn.peer_message,
        has_assistant_reply=turn.has_assistant_reply,
        query=recall_query(turn.newest_text),
        max_questions=None if model is None else model.max_questions,
        candidates=tuple(candidates),
    )
    return TypeAdapter[HookPayload](HookPayload).validate_json(encoded.model_dump_json())


def _plan(
    attempt: HookAttempt, state: HookState, compact_version: int, facts: HookPayload
) -> tuple[HookCallPlan, ...]:
    item = _Input.model_validate(facts)
    view = SkillRecallInput(
        settings=item.settings,
        isolated=item.isolated,
        compact_expected=False,
        direct_inbound=item.direct_inbound,
        peer_message=item.peer_message,
        has_assistant_reply=item.has_assistant_reply,
        query=item.query,
        max_questions=item.max_questions,
        candidates=item.candidates,
    )
    plans = plan_skill_recall(attempt, state, compact_version, view)
    if plans and plans[0].intent.key.phase == "peer_gate":
        return (*plans, *plan_skill_recall(attempt, state, compact_version, view, gate="fallback"))
    return plans


def _no_calls(payload: HookPayload, version: int, _facts: HookPayload) -> HookUpdate:
    return prepare_skill_result(HookState(*SKILL_RECALL, 1, 0, payload), version, (), None)


def _settle(
    state: HookState, version: int, plans: tuple[HookCallPlan, ...], facts: HookPayload
) -> HookUpdate:
    ranks = tuple(plan for plan in plans if plan.intent.key.phase == "rank")
    if facts.get("ranking_incomplete"):
        return prepare_skill_result(state, version, (), None)
    scores = TypeAdapter(dict[str, float]).validate_python(facts.get("scores", {}))
    return prepare_skill_result(state, version, ranks, scores)


SKILL_HOOK = PreparationHook("skill_recall", 1, _no_calls, _plan, _settle)


def fits_rank_inputs(ctx: MeivaContext, plans: tuple[HookCallPlan, ...]) -> bool:
    catalog = ctx.require_catalog()
    try:
        for plan in plans:
            request = _DecisionCall.model_validate_json(plan.inputs_json)
            spec = catalog.decision_models.get(request.model)
            if spec is None:
                return False
            check_decision_size(request.model, spec, request.state, request.questions_by_id())
    except DecisionError:
        return False
    return True


async def skill_call(ctx: MeivaContext, plan: HookCallPlan) -> HookPayload | None:
    request = _DecisionCall.model_validate_json(plan.inputs_json)
    gate = plan.intent.key.phase == "peer_gate"
    try:
        decisions = await decide(
            request.model,
            request.state,
            request.questions_by_id(),
            catalog=ctx.require_catalog(),
            keys=ctx.require_provider_keys(),
            usage_kind="skill_recall_peer_gate" if gate else "skill_recall",
            source=plan.intent.key.provider_key(),
            for_agent_id=plan.intent.key.agent_id,
            timeout=request.timeout,
            now=ctx.require_clock().now,
        )
    except (DecisionError, TimeoutError) as exc:
        logger.warning(
            "External skill recall decision unavailable ({kind})",
            kind=type(exc).__name__,
            event="skill_recall",
        )
        return None
    if gate:
        if request.floor is None:
            raise ValueError("External skill gate plan has no score floor")
        return {"passed": decisions["work"].probability("true") > request.floor}
    scores: dict[str, JsonValue] = {
        name: value.probability("true") for name, value in decisions.items()
    }
    return {"scores": scores}
