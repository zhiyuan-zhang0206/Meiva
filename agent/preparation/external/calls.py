# meiva:link agent/preparation/external/README.md

import asyncio
from hashlib import sha256

import httpx
from pydantic import BaseModel, JsonValue, TypeAdapter

from base.agents.context import MeivaContext
from base.agents.context.gateway_client.memory_search import memory_search
from base.agents.to_user import read_document, to_user_limits_from_agent
from base.api_contracts.agent_contract import GatewayUnavailable, IndexerUnavailable
from base.api_contracts.preparation import HookCallPlan, HookPayload
from base.host.env.agent_slices import MemoryRecall
from base.log import logger
from base.packages.text_budget import count_words
from base.paths import memory_dir, workspace_dir

from .model import TurnFacts
from .skill import SKILL_RECALL, skill_call, skill_facts

_MEMORY = ("meiva_memory", "passive_memory_recall")
_MEMORY_SETTINGS = TypeAdapter(MemoryRecall)
_JSON_PAYLOAD = TypeAdapter[HookPayload](HookPayload)


class _MemoryPlan(BaseModel):
    query: str
    k: int
    exclude: tuple[str, ...]
    deadline: float


async def observation(
    ctx: MeivaContext, agent_id: int, plugin: str, hook: str, turn: TurnFacts
) -> HookPayload:
    if (plugin, hook) == SKILL_RECALL:
        return skill_facts(ctx, turn)
    slices = ctx.require_agent()
    facts: HookPayload = {
        "eligible": turn.recallable,
        "newest_text": list[JsonValue](turn.newest_text),
        "isolated": slices.sandbox.eval_isolation,
        "compact_expected": False,
    }
    match plugin, hook:
        case "meiva_memory", "passive_memory_recall":
            facts["settings"] = _JSON_PAYLOAD.validate_json(
                _MEMORY_SETTINGS.dump_json(slices.memory)
            )
            facts["enabled"] = slices.memory.passive_memory_recall_enabled
        case "meiva_to_user", "panel_limit":
            facts |= await _panel_observation(ctx, agent_id)
        case _:
            pass
    return facts


async def _panel_observation(ctx: MeivaContext, agent_id: int) -> HookPayload:
    slices = ctx.require_agent()
    facts: HookPayload = {
        "words": None,
        "limit": slices.prompt.to_user_soft_limit_words,
        "cadence": slices.prompt.to_user_limit_reminder_cadence,
    }
    if slices.sandbox.eval_isolation:
        return facts
    try:
        document = await asyncio.to_thread(
            read_document,
            workspace_dir(agent_id, home=ctx.require_meiva_home()),
            limits=to_user_limits_from_agent(slices),
        )
    except (OSError, ValueError):
        logger.opt(exception=True).warning("External preparation could not read the user panel")
        return facts
    if document.content is not None:
        facts["words"] = count_words(document.content)
        digest = sha256(document.content.encode()).hexdigest()
        facts["panel_version"] = f"{document.modified_at}:{digest}"
    return facts


async def dispatch_call(ctx: MeivaContext, plan: HookCallPlan) -> HookPayload | None:
    key = plan.intent.key
    if (key.plugin, key.hook) == SKILL_RECALL:
        return await skill_call(ctx, plan)
    if (key.plugin, key.hook) != _MEMORY or key.phase != "search_and_rank":
        raise ValueError(
            f"unsupported External preparation call {key.plugin}.{key.hook}/{key.phase}"
        )
    request = _MemoryPlan.model_validate_json(plan.inputs_json)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_search_and_rank, ctx, request), timeout=request.deadline
        )
    except (GatewayUnavailable, IndexerUnavailable, TimeoutError, httpx.HTTPStatusError) as exc:
        logger.info(
            "External passive recall unavailable ({kind})",
            kind=type(exc).__name__,
            event="passive_recall",
        )
        return None


def _search_and_rank(ctx: MeivaContext, request: _MemoryPlan) -> HookPayload:
    results = memory_search(
        request.query,
        request.k,
        purpose="recall",
        exclude=request.exclude,
        timeout=request.deadline,
        attempts=1,
        context=ctx,
    )
    root = memory_dir(home=ctx.require_meiva_home())
    return {
        "hits": [
            {
                "path": hit.path,
                "description": hit.description,
                "score": hit.score,
                "chunk": hit.chunk,
            }
            for hit in results
        ],
        "present": [hit.path for hit in results if (root / hit.path).is_file()],
    }
