"""The context-breakdown wire models and the response built from one request's breakdown.

`ContextBreakdownResponse` is the body of `GET /api/agents/{id}/context-breakdown` and the base of
the run timeline's per-request context. Both the gateway and the insights service build it, so the
models and the budget resolution (the agent's model window and compaction thresholds) live here
rather than in either of them.
"""

from typing import NamedTuple

from loguru import logger
from pydantic import TypeAdapter

from base.agents.history.context_breakdown import (
    ContextBreakdownResponse as ContextBreakdownResponse,
)
from base.agents.history.context_breakdown import (
    ContextCategory as ContextCategory,
)
from base.agents.history.context_breakdown import (
    ContextSection as ContextSection,
)
from base.agents.history.context_breakdown import (
    RequestBreakdown,
)
from base.agents.model.harness_models import resolve_harness_catalog_model
from base.agents.model.model_overrides import agent_overrides
from base.db.protocols import SyncConnection, SyncPool
from base.host.env.agent_slices import ModelOverrides
from base.lm.catalog import ModelCatalog
from base.lm.context_budget import UnknownModelWindowError, resolve_context_budget
from base.lm.registry import resolve_available_model

type _StoredModelPins = dict[str, object] | None

_MODEL_PINS = TypeAdapter(tuple[_StoredModelPins, _StoredModelPins])


class AgentModelConfig(NamedTuple):
    harness: str | None
    config_overlay: object
    birth_config: object

    def model_and_overrides(self, catalog: ModelCatalog) -> tuple[str | None, ModelOverrides]:
        overlay, birth = _MODEL_PINS.validate_python((self.config_overlay, self.birth_config))
        overrides = agent_overrides(overlay, birth)
        model = (overlay or {}).get("llm_model", (birth or {}).get("llm_model"))
        if not isinstance(model, str) or not model.strip():
            return None, overrides
        if (self.harness or "meiva") != "meiva":
            model = resolve_harness_catalog_model(model, catalog.models)
        return resolve_available_model(model, models=catalog.models), overrides


_AGENT_MODEL_CONFIG = TypeAdapter(AgentModelConfig)


def agent_model_config(conn: SyncConnection, agent_id: int) -> AgentModelConfig | None:
    """Return None only when the base agent row does not exist."""
    row = conn.execute(
        "SELECT m.harness, m.config_overlay, m.birth_config FROM agents a "
        "LEFT JOIN agents_meta m ON m.id = a.id WHERE a.id = %s",
        (agent_id,),
    ).fetchone()
    return None if row is None else _AGENT_MODEL_CONFIG.validate_python(row)


def read_agent_model_config(
    pool: SyncPool,
    agent_id: int,
    *,
    catalog: ModelCatalog,
) -> tuple[str | None, ModelOverrides]:
    """Read the model and its tuning pins from the same version of the agent's row."""
    with pool.connection() as conn:
        config = agent_model_config(conn, agent_id)
    return (
        (None, ModelOverrides.from_pins(None))
        if config is None
        else config.model_and_overrides(catalog)
    )


def context_breakdown_response(
    pool: SyncPool,
    agent_id: int,
    breakdown: RequestBreakdown,
    *,
    catalog: ModelCatalog,
) -> ContextBreakdownResponse:
    """`breakdown` (one LLM request's input) with the agent's resolved window and compaction
    thresholds; the thresholds are 0 when the agent's model has no known window."""
    model, overrides = read_agent_model_config(pool, agent_id, catalog=catalog)
    max_input_tokens = soft_compact_tokens = hard_compact_tokens = 0
    try:
        if model is not None:
            budget = resolve_context_budget(model, overrides, catalog=catalog)
            max_input_tokens = budget.max_context_tokens
            soft_compact_tokens = budget.soft_compact_tokens
            hard_compact_tokens = budget.hard_compact_tokens
    except UnknownModelWindowError as exc:
        logger.warning("context-breakdown: {}", exc)

    return ContextBreakdownResponse(
        total_input_tokens=breakdown.total.tokens,
        estimated=breakdown.total.estimated,
        exact_fraction=breakdown.total.exact_fraction,
        max_input_tokens=max_input_tokens,
        soft_compact_tokens=soft_compact_tokens,
        hard_compact_tokens=hard_compact_tokens,
        sections=[ContextSection.from_node(node) for node in breakdown.sections],
        categories=[
            ContextCategory(
                kind=c.kind,
                tokens=c.total.tokens,
                estimated=c.total.estimated,
                exact_fraction=c.total.exact_fraction,
            )
            for c in breakdown.categories
        ],
    )
