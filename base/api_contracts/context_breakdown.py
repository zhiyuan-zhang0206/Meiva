"""Wire models for a context-window breakdown: the system prompt's recursive section tree, the
per-bucket token categories, and the model window and compaction thresholds."""

from __future__ import annotations

from pydantic import BaseModel, Field


# meiva:note
# One node of the system prompt's recursive section breakdown with its estimated token share
# and recursive sub-heading children when split.
class ContextSection(BaseModel):
    name: str
    tokens: int
    estimated: bool = True
    children: list[ContextSection] = Field(default_factory=list)  # pyright: ignore[reportUnknownVariableType]


# meiva:note
# One context bucket with its summed message token count, estimation flag, and exact share.
class ContextCategory(BaseModel):
    kind: str
    tokens: int
    estimated: bool
    exact_fraction: float


# meiva:note
# Wire response for context-window breakdown across categories, system-prompt sections, and
# model window/compaction thresholds.
class ContextBreakdownResponse(BaseModel):
    total_input_tokens: int
    estimated: bool
    exact_fraction: float
    max_input_tokens: int = 0
    soft_compact_tokens: int = 0
    hard_compact_tokens: int = 0
    sections: list[ContextSection]
    categories: list[ContextCategory]
