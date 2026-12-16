# meiva:note
# Full lifecycle detail for one selected agent.
#
# Directory cards and the live tree have their own bounded read contract in
# ``base.agents.observation.roster``; detailed question bodies never cross that boundary.


from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TypeGuard
from uuid import UUID

from pydantic import BaseModel

from base.agents.observation.evidence import (
    AgentAvailability,
    AgentObservation,
)
from base.api_contracts.agent_contract import (
    AgentStatus,
    Harness,
    HarnessCapabilities,
    LivenessState,
)
from base.api_contracts.question import QuestionSpec
from base.lm.catalog import ModelCatalog



# meiva:note
# One open question (`meiva.ui.ask`). The agent snapshot's `questions_awaiting_response` carries
# only the unresolved rows (the "needs response" worklist); this model also serves the per-agent
# inspector panel. `title` is the one-line headline; `content` is the optional detail body.
class OpenQuestion(BaseModel):
    id: int
    title: str
    content: str | None
    created_at: datetime
    question: QuestionSpec


# meiva:note
# Full lifecycle state of one agent.
#
# Agent lifecycle status is running or idling.
#
# `spawner` shape: "user" / "agent:<id>" / arbitrary external name — the
# frontend builds a spawn tree from this.
#
# `label` is None when not set; the frontend falls back to `#N`.
#
# `last_active_at` is the agent's real-activity clock (agents_meta column,
# written on every completed LLM turn); `last_inbound_at` is the most
# recent inbound of any kind. They differ exactly for an agent working
# through a long single turn — last_active_at stays current while
# last_inbound_at goes stale (issue #183). Both fall back to
# spawned_at before any activity/inbound. The frontend sorts
# within status groups by last_active_at desc.
#
# `questions_awaiting_response` is the agent's unresolved questions,
# oldest first — empty when it is not waiting on the user.
#
# `supports_vision` describes the effective model, resolved as the agent host
# resolves it (`_effective_model`: overlay over birth stamp over the live
# default).
# It uses `base.lm.factory.model_supports_vision`, the same capability
# lookup as the message API's image-content gate.
class AgentSnapshot(BaseModel):
    agent_id: int
    display_to_user: bool = True
    spawner: str
    fork_source_agent_id: int | None
    fork_source_checkpoint_id: str | None
    status: AgentStatus
    harness: Harness
    capabilities: HarnessCapabilities
    spawned_at: datetime
    last_active_at: datetime
    last_inbound_at: datetime
    label: str | None
    machine: str
    supports_vision: bool | None
    llm_model: str | None = None
    reasoning_effort: str | None = None
    config_overlay: dict[str, object] | None = None
    # Gateway-owned liveness projection (Task #1174): 'online' = the machine is
    # meiva:note
    # reachable; 'offline' = machine unreachable (2 consecutive failed
    # status_probe); 'unknown' = the gateway has not judged this row (fresh row /
    # unregistered machine), never evidence of a healthy owner. Written only
    # by the gateway heartbeat daemon's liveness pass; `status` stays lifecycle
    # intent. `last_probe_at` preserves the actual machine observation time.
    liveness_state: LivenessState
    last_probe_at: datetime | None
    last_launch_attempt_id: UUID | None = None
    availability: AgentAvailability | None = None
    observation: AgentObservation | None = None
    questions_awaiting_response: list[OpenQuestion]
    has_unread_user_messages: bool
    # meiva:note
    # How the agent's external harness session ended (task #5616): None while it runs
    # or when nothing was ever recorded — the built-in meiva loop has no CLI child and
    # records nothing, so None there means "not applicable", never "exited cleanly";
    # 0 = the child exited normally; non-zero = it exited abnormally.
    harness_exit_code: int | None = None
    harness_exit_at: datetime | None = None
    # meiva:note
    # Most recent fatal turn timestamp and sanitized error summary since the last
    # completed turn, normal self-termination, or resurrect; NULL when healthy.
    last_turn_fatal_at: datetime | None = None
    last_turn_fatal_reason: str | None = None
    # meiva:note
    # The recovery breaker (`base/agents/recovery/breaker.py`): consecutive provider rejections or
    # harness quota exhaustions since the last completed turn, and the class of the latest one
    # ('quota_exhausted', 'billing', ...). At or above the halt threshold the agent is stopped:
    # nothing automatic wakes it, and a new chat or an operator restart resumes it.
    permanent_reject_streak: int = 0
    last_permanent_reject_reason: str | None = None


def _is_config_map(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, Mapping)


# meiva:note
# A stored configuration map (`config_overlay` / `birth_config`, jsonb): None when unset,
# otherwise a mapping; anything else is corrupt stored configuration.
def _config_map(value: object, name: str) -> Mapping[str, object] | None:
    if value is None:
        return None
    if not _is_config_map(value):
        raise ValueError(f"{name} must be a configuration map")
    return value


# meiva:note
# An agent's merged pin map (`config_overlay` over `birth_config`), read the way the agent host
# reads it: an `llm_model` that is not a model name is corrupt stored configuration and fails the
# read, never reading as an unpinned agent.
def _pins_of(config_overlay: object, birth_config: object) -> dict[str, object]:
    from base.config.agent_pins import resolve_agent_config_pins

    overlay = _config_map(config_overlay, "config_overlay")
    if overlay is not None and "llm_model" in overlay and not isinstance(overlay["llm_model"], str):
        raise ValueError("config_overlay.llm_model must be a model name")
    birth = _config_map(birth_config, "birth_config")
    if birth is not None and "llm_model" in birth and not isinstance(birth["llm_model"], str):
        raise ValueError("birth_config.llm_model must be a model name")
    return resolve_agent_config_pins(overlay, birth)


# meiva:link base/agents/observation/README.md
def agent_supports_vision(
    config_overlay: object,
    birth_config: object,
    *,
    catalog: ModelCatalog | None,
) -> bool | None:
    from base.lm.factory import model_supports_vision

    pins = _pins_of(config_overlay, birth_config)
    if catalog is None:
        return None
    model = _model_of_pins(pins, catalog=catalog)
    return None if model is None else model_supports_vision(model, catalog=catalog)


# meiva:note
# The model and reasoning effort an agent's own calls run with, resolved the way its host
# resolves them: a withdrawn model id reads as its registered fallback, and an unpinned effort
# reads as that model's own default rather than a blank — the two facts a reader checks before
# judging a row's behaviour. A subscription harness agent stores the selection its launch probe
# settled, so the same pins answer for it. Both are unknown (`None`) when the model catalog is
# unavailable: the card then says nothing rather than guessing a model.
# meiva:link base/agents/observation/README.md
def agent_model_and_effort(
    config_overlay: object,
    birth_config: object,
    *,
    catalog: ModelCatalog | None,
) -> tuple[str | None, str | None]:
    from base.lm.registry import resolve_setting

    if catalog is None:
        return None, None
    pins = _pins_of(config_overlay, birth_config)
    model = _model_of_pins(pins, catalog=catalog)
    if model is None:
        return None, None
    effort = resolve_setting(
        "reasoning_effort",
        model=model,
        models=catalog.models,
        explicit=pins.get("reasoning_effort"),
    )
    return model, effort or None


def _model_of_pins(pins: Mapping[str, object], *, catalog: ModelCatalog) -> str | None:
    from base.lm.registry import resolve_available_model

    pinned = pins.get("llm_model")
    if not isinstance(pinned, str) or not pinned.strip():
        return None
    return resolve_available_model(pinned, models=catalog.models)
















