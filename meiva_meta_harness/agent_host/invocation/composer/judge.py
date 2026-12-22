"""The decision model one Agent's settings select, ready to answer yes/no questions."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

import httpx

from base.lm.decision.call import check_decision_size, decide
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.provider import ProviderRegistrationError
from base.lm.decision.providers.registry import build_decision_catalog
from base.lm.decision_types import DecisionModelSpec, YesNo
from base.lm.provider_keys import ProviderKeys
from base.lm.usage.recording import CallRecorder
from base.log import logger

from ..provider.session_config import HostHarnessConfig


@dataclass(frozen=True, slots=True)
class Judge:
    model: str
    spec: DecisionModelSpec
    catalog: DecisionCatalog
    keys: ProviderKeys
    agent: UUID
    transport: httpx.AsyncBaseTransport | None
    now: datetime

    async def probabilities(
        self,
        state: str,
        batches: Sequence[Mapping[str, YesNo]],
        *,
        purpose: str,
        deadline: float,
    ) -> dict[str, float]:
        """P(yes) of every question, one concurrent request per batch.

        All batches are measured before the first is sent. A failed request raises an
        `ExceptionGroup` and cancels the others.
        """
        for questions in batches:
            check_decision_size(self.model, self.spec, state, questions)

        async def ask(questions: Mapping[str, YesNo]) -> dict[str, float]:
            decisions = await decide(
                self.model,
                state,
                questions,
                catalog=self.catalog,
                keys=self.keys,
                usage_kind=purpose,
                for_agent_id=self.agent,
                timeout=deadline,
                transport=self.transport,
                now=lambda: self.now,
            )
            return {key: decision.probability("true") for key, decision in decisions.items()}

        async with asyncio.timeout(deadline), asyncio.TaskGroup() as group:
            asked = [group.create_task(ask(questions)) for questions in batches]
        return {key: value for task in asked for key, value in task.result().items()}


# meiva:note
# `None` when this machine cannot ask the model. A missing key is an ordinary setup and stays
# silent; a file that does not parse or a model nobody declares is a mistake and is logged.
def judge_for(
    config: HostHarnessConfig,
    agent: UUID,
    transport: httpx.AsyncBaseTransport | None,
    now: datetime,
    recorder: CallRecorder,
) -> Judge | None:
    model = config.settings.slices.skill_recall.skill_recall_model
    try:
        catalog = replace(build_decision_catalog(home=config.meiva_home), recorder=recorder)
        keys = ProviderKeys(config.settings.credentials().delivered())
    except (OSError, ValueError, ProviderRegistrationError) as exc:
        logger.warning("[skill-recall] skip: {}", exc, event="skill_recall")
        return None
    spec = catalog.models.get(model)
    if spec is None:
        logger.warning("[skill-recall] skip: no decision model {!r}", model, event="skill_recall")
        return None
    provider = catalog.provider_of(model)
    if provider.requires_key and not keys.present(provider.key_env):
        return None
    return Judge(model, spec, catalog, keys, agent, transport, now)
