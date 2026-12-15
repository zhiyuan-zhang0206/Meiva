from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from base.api_contracts.agent_contract import (
    Harness,
    HarnessBilling,
    HarnessStatus,
    ProbedHarnessModel,
)
from base.lm.registry import ReferenceTps


class ModelPricing(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": ("Per-million-token pricing for one model (USD).")}
    )

    input: float
    cache_read: float
    output: float
    cache_write_5m: float | None = None
    cache_write_1h: float | None = None
    cache_write_30m: float | None = None


class HarnessModelOption(BaseModel):
    id: str
    reasoning_effort_options: list[str] = Field(default_factory=list)
    reasoning_effort_default: str | None = None


class HarnessAvailability(BaseModel):
    harness: Harness
    status: HarnessStatus
    reason: str
    launchable: bool
    billing: HarnessBilling
    models: list[HarnessModelOption] = Field(default_factory=list)

    def to_probed_models(self) -> tuple[ProbedHarnessModel, ...]:
        return tuple(
            ProbedHarnessModel(
                id=item.id,
                reasoning_effort_options=tuple(item.reasoning_effort_options),
                reasoning_effort_default=item.reasoning_effort_default,
            )
            for item in self.models
        )


class ModelInfo(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": ("Per-model metadata surfaced in the spawn picker.")}
    )

    provider: str
    context_window: int
    pricing: ModelPricing | None = None
    reference_tps: ReferenceTps | None = None
    fast_of: str | None = None
    reasoning_effort_options: list[str] | None = None
    reasoning_effort_default: str | None = None
    superseded_by: str | None = None


class ModelsResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": ("GET /api/models — model picker source for the spawn UI.")
        }
    )

    providers: dict[str, list[str]]
    models: dict[str, ModelInfo]
