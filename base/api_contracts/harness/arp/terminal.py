"""ARP terminal events."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import AwareDatetime, with_config

from base.api_contracts.harness.results import CommittedTurn
from base.api_contracts.harness.version import ARP_CONFIG, Nonempty


# meiva:note
# `input_tokens` is the whole input a turn was billed for, cache reads and cache
# writes included; the two cache fields are the subsets that priced differently.
# That is the shape `base/lm/pricing.quote` requires, and it is the one LangChain
# hands the built-in runtime. Providers disagree on the raw field — Anthropic
# reports the uncached remainder, OpenAI already totals — so each adapter folds
# its provider's numbers into this shape at its mapping boundary, and every
# consumer downstream can add them up without asking which harness produced them.
# meiva:link meiva_meta_harness/harness/docs/harness.md
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_creation_input_tokens=(
                self.cache_creation_input_tokens + other.cache_creation_input_tokens
            ),
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
        )


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class TurnCompleted:
    turn_id: Nonempty
    session_id: str | None
    text: str
    subtype: str
    is_error: bool
    interrupted: bool
    stop_reason: str | None
    num_turns: int
    duration_ms: int
    usage: Usage
    cost_usd: float | None
    cumulative_cost_usd: float | None
    permission_denials: tuple[str, ...]
    steps: tuple[Usage, ...] = ()
    # meiva:note
    # A failed API call is reported as `is_error=True` with `subtype="success"` and this status
    # (`api_error_status`), per the Claude SDK's own ResultMessage. Carried to the fault message so a
    # 400 is named as one instead of being reported as a successful stop.
    api_error_status: int | None = None
    errors: tuple[str, ...] = ()
    # meiva:note
    # The process generation the turn ended under (see `InputReceived`). 0 means the adapter
    # does not stamp generations yet.
    generation: int = 0
    # meiva:note
    # Error category from an API-error assistant frame (such as Claude's `<synthetic>`
    # `authentication_failed` frame) when the trailing result carries `errors=[]` and
    # `subtype="success"`.
    error_code: str | None = None
    usage_uncertain: bool = False
    committed: CommittedTurn | None = None
    type: Literal["turn_completed"] = field(default="turn_completed", kw_only=True)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class QuotaFault:
    detail: str
    resets_at: AwareDatetime | None
    replayable: bool


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class TurnFaulted:
    turn_id: Nonempty
    error: Nonempty
    quota: QuotaFault | None = None
    type: Literal["turn_faulted"] = field(default="turn_faulted", kw_only=True)
