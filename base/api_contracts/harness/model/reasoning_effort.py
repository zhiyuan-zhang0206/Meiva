"""Reasoning-effort vocabulary and exact per-model validation.

Split out of `meiva_harness/lm/factory.py` (its companion module — factory re-exports
these names, so callers and tests keep importing from factory). Provider plugins
own endpoint vocabularies and wire switches. This module keeps only the shared
``reasoning_effort`` vocabulary, its public SDK enum/coercion surface,
validation against a plugin's declared levels without remapping the selection, and
the nearest declared level for a caller that did not choose the model.
"""

from __future__ import annotations

from enum import StrEnum

# meiva:note
# Raw per-agent effort settings include Gemini's minimal and Codex's ultra alongside the public
# ReasoningEffort enum. Native API models validate against their own declared effort_levels.
EFFORT_VOCAB: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
)


class ReasoningEffort(StrEnum):
    """Reasoning-effort levels, ordered from weakest to strongest.

    A member and its string value are interchangeable."""

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


def coerce_effort(effort: object, *, example: str) -> ReasoningEffort | None:
    """Normalize the public `effort` knob onto the enum; None passes through.

    The one effort contract for the SDK batch entry points (`meiva.web.fetch` /
    `meiva.understand`): a `ReasoningEffort` member or its literal string value
    normalizes to the enum; None (fetch's "keep the settings default") passes
    through. `example` names the calling API in error messages.

    Raises:
        TypeError: `effort` is neither a string nor a `ReasoningEffort` member.
        ValueError: a string outside the public vocabulary. `minimal` is
            gemini-internal (a `thinking_level`, not a cross-provider effort
            level) and is rejected here — it is not a `ReasoningEffort` member.
    """
    if effort is None:
        return None
    if not isinstance(effort, (str, ReasoningEffort)):
        raise TypeError(
            f"effort must be a ReasoningEffort member or one of "
            f"{'/'.join(e.value for e in ReasoningEffort)}, got {type(effort).__name__}. "
            f"Example: {example}"
        )
    try:
        return ReasoningEffort(effort)
    except ValueError:
        raise ValueError(
            f"unknown effort {effort!r} — expected one of "
            f"{'/'.join(e.value for e in ReasoningEffort)}. "
            f"Example: {example}"
        ) from None


def nearest_effort(effort: str, levels: tuple[str, ...]) -> str:
    """The strongest of `levels` that is not above `effort`, else the weakest of them."""
    ranked = sorted(levels, key=EFFORT_VOCAB.index)
    at_most = [level for level in ranked if EFFORT_VOCAB.index(level) <= EFFORT_VOCAB.index(effort)]
    return at_most[-1] if at_most else ranked[0]


def effort_note(model: str, asked: str, used: str) -> str:
    """The line that ends an answer whose model does not have the `asked` effort, else empty."""
    if asked == used:
        return ""
    return f"\n\n[effort: {model} has no {str(asked)!r}, so it ran at {str(used)!r}]"


def validate_effort(effort: str, allowed: tuple[str, ...], *, target: str) -> str:
    """Accept an exact model-supported effort value or reject it before dispatch."""
    if effort in allowed:
        return effort
    if effort not in EFFORT_VOCAB:
        raise ValueError(
            f"unknown reasoning effort {effort!r} — expected one of {'/'.join(EFFORT_VOCAB)}"
        )
    raise ValueError(
        f"unsupported reasoning effort {effort!r} for {target} — "
        f"expected one of {'/'.join(allowed)} (or empty for the model default)"
    )
