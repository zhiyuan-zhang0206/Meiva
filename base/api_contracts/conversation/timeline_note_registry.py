"""Two-layer declarative registry for `system_note` types and rendering icons.

Layer 1 belongs to Meta Harness core (cross-harness notes such as peer agent messages,
structured question answers, and platform notices). Layer 2 holds declarative descriptors
registered by individual harnesses (`Harness.MEIVA` for the `meiva_harness/` package,
`Harness.CLAUDE_CODE`, `Harness.CODEX`, and `Harness.ANTIGRAVITY`) so clients can render
each note with its own label and icon without hardcoding harness internals in core.
Unknown `(note_harness, note_type)` pairs resolve cleanly to `DEFAULT_SYSTEM_NOTE_DESCRIPTOR`.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from base.api_contracts.agent_contract import Harness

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
    """Declarative display metadata for one Meta Harness or Harness `system_note` type."""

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
        harness=Harness.MEIVA,
        note_type="background_task",
        label="Background task",
        icon="cog",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.CLAUDE_CODE,
        note_type="background_task",
        label="Background task",
        icon="cog",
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
        note_type="background_task",
        label="Background task",
        icon="cog",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.ANTIGRAVITY,
        note_type="subagent_message",
        label="Sub-agent message",
        icon="messages-square",
    ),
    HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.ANTIGRAVITY,
        note_type="scheduled_wake",
        label="Scheduled wake",
        icon="clock",
    ),
)

TIMELINE_NOTE_REGISTRY: Final[tuple[HarnessNoteDescriptor, ...]] = (
    *CORE_NOTE_DESCRIPTORS,
    *HARNESS_NOTE_DESCRIPTORS,
)


def validate_note_registry(
    core: tuple[HarnessNoteDescriptor, ...],
    harness_notes: tuple[HarnessNoteDescriptor, ...],
) -> tuple[HarnessNoteDescriptor, ...]:
    """Validate uniqueness and non-shadowing invariants across both registry layers."""
    core_types: set[str] = set()
    for descriptor in core:
        if descriptor.layer != "meta_harness":
            raise ValueError(f"Non-core descriptor in core layer: {descriptor.note_type}")
        if descriptor.note_type in core_types:
            raise ValueError(f"Duplicate core note descriptor: {descriptor.note_type}")
        core_types.add(descriptor.note_type)

    harness_keys: set[tuple[Harness, str]] = set()
    for descriptor in harness_notes:
        if descriptor.layer != "harness" or descriptor.harness is None:
            raise ValueError(f"Non-harness descriptor in harness layer: {descriptor.note_type}")
        if descriptor.note_type in core_types:
            raise ValueError(
                f"Harness {descriptor.harness.value} cannot shadow core note type "
                f"{descriptor.note_type!r}"
            )
        key = (descriptor.harness, descriptor.note_type)
        if key in harness_keys:
            raise ValueError(
                f"Duplicate harness note descriptor: {descriptor.harness.value}/{descriptor.note_type}"
            )
        harness_keys.add(key)

    return (*core, *harness_notes)


def _coerce_harness(harness: Harness | str | None) -> Harness | None:
    if harness is None or isinstance(harness, Harness):
        return harness
    try:
        return Harness(harness)
    except ValueError:
        return None


def lookup_note_descriptor(
    note_type: str | None,
    harness: Harness | str | None = None,
) -> HarnessNoteDescriptor:
    """Resolve a `system_note` descriptor, falling back to `DEFAULT_SYSTEM_NOTE_DESCRIPTOR`.

    Lookup order is strict: `(harness, note_type)` in Layer 2, then `note_type` in Layer 1,
    then the generic fallback descriptor. A missing or unrecognized `harness` never guesses
    another harness's internal descriptor.
    """
    if note_type is None:
        return DEFAULT_SYSTEM_NOTE_DESCRIPTOR
    resolved_harness = _coerce_harness(harness)
    if resolved_harness is not None:
        for descriptor in HARNESS_NOTE_DESCRIPTORS:
            if descriptor.harness is resolved_harness and descriptor.note_type == note_type:
                return descriptor
    for descriptor in CORE_NOTE_DESCRIPTORS:
        if descriptor.note_type == note_type:
            return descriptor
    return DEFAULT_SYSTEM_NOTE_DESCRIPTOR


def is_registered_note_type(
    note_type: str,
    harness: Harness | str | None = None,
) -> bool:
    """Return True when `(harness, note_type)` matches an explicit Layer 1 or Layer 2 entry."""
    return lookup_note_descriptor(note_type, harness) is not DEFAULT_SYSTEM_NOTE_DESCRIPTOR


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
