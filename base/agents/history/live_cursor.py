"""Ordering keys and opaque cursors for live Chat timeline pages.

One managed key tuple orders both inbox rows and CLI-origin turns:
`inbox_id` rows are `(inbox_id, 0, 0)` and CLI turns are
`(after_inbox_id, 1, publication_id)`. The attached home keeps its own
binding/signature cursor format. This module is pure: it only encodes,
decodes and validates those values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Annotated

from pydantic import AfterValidator, Field

from base.api_contracts.runtime_event import MAX_SEQ

MAX_TIMELINE_CURSOR_LENGTH = 256
MANAGED_CURSOR_PREFIX = "seq1"
ATTACHED_CURSOR_PREFIX = "attached"
_INBOX_RANK = 0
_CLI_TURN_RANK = 1
_DECIMAL = re.compile(r"^(0|[1-9][0-9]*)$")
_HEX = re.compile(r"^(0|[1-9a-f][0-9a-f]*)$")
_BINDING = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _bounded(value: int, *, name: str, minimum: int) -> int:
    if type(value) is not int or not minimum <= value <= MAX_SEQ:
        raise ValueError(f"{name} must be an integer in {minimum}..{MAX_SEQ}")
    return value


def _parse_int(raw: str, *, name: str, minimum: int, base: int = 10) -> int:
    pattern = _DECIMAL if base == 10 else _HEX
    if pattern.fullmatch(raw) is None:
        raise ValueError(f"Malformed timeline cursor {name}")
    value = int(raw, base)
    if not minimum <= value <= MAX_SEQ:
        raise ValueError(f"Timeline cursor {name} is out of range")
    return value


def _bounded_text(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_TIMELINE_CURSOR_LENGTH:
        raise ValueError("Timeline cursor length is invalid")
    return value


@dataclass(frozen=True, slots=True, order=True)
class TimelineKey:
    """The managed ordering tuple `(anchor, rank, publication_id)`."""

    anchor: int
    rank: int
    publication_id: int

    def __post_init__(self) -> None:
        _ = _bounded(self.anchor, name="anchor", minimum=0)
        if type(self.rank) is not int or self.rank not in (_INBOX_RANK, _CLI_TURN_RANK):
            raise ValueError("Timeline key rank must be 0 or 1")
        _ = _bounded(self.publication_id, name="publication", minimum=0)
        if self.rank == _INBOX_RANK:
            if self.anchor < 1 or self.publication_id != 0:
                raise ValueError("An inbox timeline key is (inbox_id, 0, 0)")
        elif self.publication_id < 1:
            raise ValueError("A CLI timeline key needs a publication id")

    @classmethod
    def inbox(cls, inbox_id: int) -> TimelineKey:
        return cls(
            _bounded(inbox_id, name="inbox_id", minimum=1),
            _INBOX_RANK,
            0,
        )

    @classmethod
    def cli_turn(cls, after_inbox_id: int, publication_id: int) -> TimelineKey:
        return cls(
            _bounded(after_inbox_id, name="after_inbox_id", minimum=0),
            _CLI_TURN_RANK,
            _bounded(publication_id, name="publication_id", minimum=1),
        )

    @property
    def is_inbox(self) -> bool:
        return self.rank == _INBOX_RANK

    @property
    def is_cli_turn(self) -> bool:
        return self.rank == _CLI_TURN_RANK

    @property
    def wire_key(self) -> str:
        if self.is_inbox:
            return f"inbox:{self.anchor}"
        return f"cli:{self.anchor}:{self.publication_id}"


@dataclass(frozen=True, slots=True)
class TimelineCursor:
    """The opaque continuation for a managed inbox/CLI timeline row."""

    key: TimelineKey

    def encode(self) -> str:
        return (
            f"{MANAGED_CURSOR_PREFIX}:{self.key.anchor}:{self.key.rank}:{self.key.publication_id}"
        )

    @classmethod
    def decode(cls, value: str) -> TimelineCursor:
        _ = _bounded_text(value)
        parts = value.split(":")
        if len(parts) != 4 or parts[0] != MANAGED_CURSOR_PREFIX:
            raise ValueError("Invalid managed timeline cursor")
        key = TimelineKey(
            _parse_int(parts[1], name="anchor", minimum=0),
            _parse_int(parts[2], name="rank", minimum=0),
            _parse_int(parts[3], name="publication", minimum=0),
        )
        return cls(key)


@dataclass(frozen=True, slots=True)
class AttachedCursor:
    """The opaque continuation for an attached home's merged timeline."""

    binding: str
    signature: str
    upper: int
    native: int
    inbox: int
    publication: int

    def __post_init__(self) -> None:
        if _BINDING.fullmatch(self.binding) is None:
            raise ValueError("Invalid attached Chat binding")
        _ = _bounded(self.upper, name="upper", minimum=0)
        _ = _bounded(self.native, name="native", minimum=0)
        _ = _bounded(self.inbox, name="inbox", minimum=0)
        _ = _bounded(self.publication, name="publication", minimum=0)
        if self.native > self.upper:
            raise ValueError("Attached Chat native position exceeds its bound")
        if self.upper == 0 and (self.native != 0 or self.signature):
            raise ValueError("An attached cursor without a record has no signature")
        if self.upper > 0 and not self.signature:
            raise ValueError("An attached cursor needs its record signature")
        if ":" in self.signature or len(self.signature) > 128:
            raise ValueError("Invalid attached Chat signature")

    def encode(self) -> str:
        return (
            f"{ATTACHED_CURSOR_PREFIX}:{self.binding}:{self.signature}:"
            f"{self.upper:x}:{self.native:x}:{self.inbox:x}:{self.publication:x}"
        )

    @classmethod
    def decode(cls, value: str) -> AttachedCursor:
        _ = _bounded_text(value)
        parts = value.split(":")
        if len(parts) != 7 or parts[0] != ATTACHED_CURSOR_PREFIX:
            raise ValueError("Invalid attached Chat cursor")
        return cls(
            parts[1],
            parts[2],
            _parse_int(parts[3], name="upper", minimum=0, base=16),
            _parse_int(parts[4], name="native", minimum=0, base=16),
            _parse_int(parts[5], name="inbox", minimum=0, base=16),
            _parse_int(parts[6], name="publication", minimum=0, base=16),
        )


def validate_timeline_cursor(value: str) -> str:
    """Validate either cursor format and return the unchanged opaque value."""
    if value.startswith(f"{MANAGED_CURSOR_PREFIX}:"):
        _ = TimelineCursor.decode(value)
    elif value.startswith(f"{ATTACHED_CURSOR_PREFIX}:"):
        _ = AttachedCursor.decode(value)
    else:
        raise ValueError("Invalid timeline cursor")
    return value


LiveCursor = Annotated[
    str,
    Field(min_length=1, max_length=MAX_TIMELINE_CURSOR_LENGTH),
    AfterValidator(validate_timeline_cursor),
]
