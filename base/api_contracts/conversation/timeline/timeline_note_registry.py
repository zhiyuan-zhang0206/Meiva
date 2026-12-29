"""Two-layer declarative registry for `system_note` types and rendering icons.

Layer 1 belongs to the Multi-Harness Runtime core (cross-harness notes such as peer agent messages,
structured question answers, platform notices,
background task results and scheduled wakes). Layer 2 holds declarative descriptors
registered by individual harnesses (`Harness.MEIVA` for the `meiva_harness/` package,
`Harness.CLAUDE_CODE`, `Harness.CODEX`, and `Harness.ANTIGRAVITY`) so clients can render
each note with its own label and icon without hardcoding harness internals in core.
Unknown `(note_harness, note_type)` pairs resolve cleanly to `DEFAULT_SYSTEM_NOTE_DESCRIPTOR`.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from base.api_contracts.runtime.agent.agent_contract import Harness

type NoteTypeKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
type NoteIconKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
type NoteLabel = Annotated[str, Field(min_length=1, max_length=64)]


def parse_harness(value: object) -> Harness:
    if isinstance(value, Harness):
        return value
    try:
        return Harness(value)
    except (TypeError, ValueError):
        allowed = ", ".join(h.value for h in Harness)
        raise ValueError(f"harness must be one of: {allowed}") from None


# Strict Pydantic models reject plain strings for StrEnum in Python mode; BeforeValidator
# accepts both enum members and exact wire strings while still rejecting unknown values.
StrictHarness = Annotated[Harness, BeforeValidator(parse_harness)]


class HarnessNoteDescriptor(BaseModel):
    """Display metadata for one `system_note` type of the Meiva Multi-Harness Runtime (MMHR) or a Harness."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    layer: Literal["meta_harness", "harness"]
    harness: StrictHarness | None = None
    note_type: NoteTypeKey
    label: NoteLabel
    icon: NoteIconKey

    @model_validator(mode="after")
    def _validate_layer_harness(self) -> Self:
        if self.layer == "meta_harness" and self.harness is not None:
            raise ValueError("meta_harness note descriptors must not declare a harness")
        if self.layer == "harness" and self.harness is None:
            raise ValueError("harness note descriptors must declare their owning harness")
        return self


DEFAULT_SYSTEM_NOTE_DESCRIPTOR: Final[HarnessNoteDescriptor] = HarnessNoteDescriptor(
    layer="meta_harness",
    harness=None,
    note_type="system_note",
    label="System note",
    icon="sticky-note",
)

CORE_NOTE_DESCRIPTORS: Final[tuple[HarnessNoteDescriptor, ...]] = (
    HarnessNoteDescriptor(
        layer="meta_harness",
        harness=None,
        note_type="peer_message",
        label="Peer message",
        icon="messages-square",
    ),
    HarnessNoteDescriptor(
        layer="meta_harness",
        harness=None,
        note_type="question_answer",
        label="Question answer",
        icon="message-circle-check",
    ),
    HarnessNoteDescriptor(
        layer="meta_harness",
        harness=None,
        note_type="platform_notice",
        label="Platform notice",
        icon="info",
    ),
    HarnessNoteDescriptor(
        layer="meta_harness",
        harness=None,
        note_type="background_task",
        label="Background task",
        icon="cog",
    ),
    HarnessNoteDescriptor(
        layer="meta_harness",
        harness=None,
        note_type="scheduled_wake",
        label="Scheduled wake",
        icon="clock",
    ),
)

HARNESS_NOTE_DESCRIPTORS: Final[tuple[HarnessNoteDescriptor, ...]] = (
    # Harness.MEIVA ("meiva") is the canonical wire identifier for meiva_harness/.
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.MEIVA,
        note_type="attach",
        label="Attachment",
        icon="paperclip",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.MEIVA,
        note_type="compact_summary",
        label="Context summary",
        icon="archive",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.MEIVA,
        note_type="compact_request",
        label="Compact request",
        icon="minimize-2",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.CLAUDE_CODE,
        note_type="compact_summary",
        label="Context summary",
        icon="archive",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.CODEX,
        note_type="compact_summary",
        label="Context summary",
        icon="archive",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.ANTIGRAVITY,
        note_type="compact_summary",
        label="Context summary",
        icon="archive",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.ANTIGRAVITY,
        note_type="subagent_message",
        label="Sub-agent message",
        icon="messages-square",
    ),
)


def export_note_registry() -> dict[str, object]:
    """Return a JSON-serializable view of both registry layers for frontend codegen."""
    by_harness: dict[str, dict[str, dict[str, object]]] = {}
    for descriptor in HARNESS_NOTE_DESCRIPTORS:
        if descriptor.harness is not None:
            by_harness.setdefault(descriptor.harness.value, {})[descriptor.note_type] = (
                descriptor.model_dump(mode="json")
            )
    return {
        "default": DEFAULT_SYSTEM_NOTE_DESCRIPTOR.model_dump(mode="json"),
        "core": {
            descriptor.note_type: descriptor.model_dump(mode="json")
            for descriptor in CORE_NOTE_DESCRIPTORS
        },
        "harnesses": by_harness,
    }
