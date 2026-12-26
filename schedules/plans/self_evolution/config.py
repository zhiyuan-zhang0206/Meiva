"""Configuration, OR trigger thresholds, and cursor state for the self-evolution schedule."""

from __future__ import annotations

from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

FLEET_ACTIVITY_PATH: Final[str] = "/api/fleet/activity"
DEFAULT_MIN_USER_MESSAGES: Final[int] = 300
DEFAULT_MIN_TURNS: Final[int] = 2000
DEFAULT_MIN_SPAWNED_AGENTS: Final[int] = 150
DEFAULT_MIN_COST_USD: Final[float] = 800.0
DEFAULT_MIN_ACTIVE_WORK_HOURS: Final[float] = 50.0
DEFAULT_MAX_ELAPSED_HOURS: Final[float] = 168.0
DEFAULT_LIMIT_PER_HOST: Final[int] = 5000
DEFAULT_TOP_AGENTS_LIMIT: Final[int] = 20
DEFAULT_FAILED_TURNS_LIMIT: Final[int] = 20


def parse_owner_target(raw: str) -> int | UUID:
    """Parse an owner agent target written as a UUID string or positive integer alias."""
    stripped = raw.strip()
    if not stripped:
        raise ValueError("owner_agent must not be empty")
    try:
        return UUID(stripped)
    except ValueError:
        pass
    if stripped.isascii() and stripped.isdigit():
        alias = int(stripped)
        if alias > 0:
            return alias
    raise ValueError(f"owner_agent must be a UUID or positive integer alias, got {raw!r}")


class SelfEvolutionThresholds(BaseModel):
    """Multi-metric OR trigger thresholds; setting a field to `None` disables that dimension."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    min_user_messages: int | None = Field(default=DEFAULT_MIN_USER_MESSAGES, ge=1)
    min_turns: int | None = Field(default=DEFAULT_MIN_TURNS, ge=1)
    min_spawned_agents: int | None = Field(default=DEFAULT_MIN_SPAWNED_AGENTS, ge=1)
    min_cost_usd: float | None = Field(default=DEFAULT_MIN_COST_USD, gt=0)
    min_output_tokens: int | None = Field(default=None, ge=1)
    min_active_work_hours: float | None = Field(default=DEFAULT_MIN_ACTIVE_WORK_HOURS, gt=0)
    max_elapsed_hours: float | None = Field(default=DEFAULT_MAX_ELAPSED_HOURS, gt=0)

    @model_validator(mode="after")
    def _require_at_least_one_threshold(self) -> SelfEvolutionThresholds:
        values = (
            self.min_user_messages,
            self.min_turns,
            self.min_spawned_agents,
            self.min_cost_usd,
            self.min_output_tokens,
            self.min_active_work_hours,
            self.max_elapsed_hours,
        )
        if all(value is None for value in values):
            raise ValueError("at least one self-evolution threshold must be enabled")
        return self


class SelfEvolutionConfig(BaseModel):
    """Runtime configuration loaded from `$MEIVA_HOME/self_evolution/config.json`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    owner_agent: str
    thresholds: SelfEvolutionThresholds = Field(default_factory=SelfEvolutionThresholds)
    limit_per_host: int = Field(default=DEFAULT_LIMIT_PER_HOST, ge=1, le=50000)
    top_agents_limit: int = Field(default=DEFAULT_TOP_AGENTS_LIMIT, ge=0, le=100)
    failed_turns_limit: int = Field(default=DEFAULT_FAILED_TURNS_LIMIT, ge=0, le=100)

    @field_validator("owner_agent")
    @classmethod
    def _validate_owner_agent(cls, value: str) -> str:
        _ = parse_owner_target(value)
        return value.strip()

    def exclude_agents(self) -> list[str]:
        """Exclude the owner agent itself when configured by UUID so its own loop does not self-trigger."""
        target = parse_owner_target(self.owner_agent)
        return [str(target)] if isinstance(target, UUID) else []


class SelfEvolutionState(BaseModel):
    """Persistent per-host cursors, window start, and round counters stored in `state.json`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    host_cursors: dict[str, str] = Field(default_factory=dict)
    window_started_at: str | None = None
    last_batch_id: str | None = None
    rounds: int = Field(default=0, ge=0)
    messages_since_verification: int = Field(default=0, ge=0)
    turns_since_verification: int = Field(default=0, ge=0)
