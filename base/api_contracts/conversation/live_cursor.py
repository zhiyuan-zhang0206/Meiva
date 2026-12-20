"""Opaque cursors for live Chat timeline pages.

A managed row continues from one stored per-agent sequence, encoded as
`seq1:<seq>`. An attached home keeps the selected record's boundary positions
beside the MMH sequence stream: `attached:<binding>:<signature>:<upper>:<native>:<mmh_seq>`.
This module is pure: it only encodes, decodes and validates those values.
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
_DECIMAL = re.compile(r"^(0|[1-9][0-9]*)$")
_HEX = re.compile(r"^(0|[1-9a-f][0-9a-f]*)$")
_BINDING = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

# One ECMA-262 regex for both cursor formats; the JSON Schema validator and the Python
# decoder below share this shape. Numeric range checks stay in the decoder too.
_SEQ_DECIMAL = (
    r"(?:[1-9]|[1-9][0-9]{1}|[1-9][0-9]{2}|[1-9][0-9]{3}|[1-9][0-9]{4}|"
    r"[1-9][0-9]{5}|[1-9][0-9]{6}|[1-9][0-9]{7}|[1-9][0-9]{8}|[1-9][0-9]{9}|"
    r"[1-9][0-9]{10}|[1-9][0-9]{11}|[1-9][0-9]{12}|[1-9][0-9]{13}|"
    r"[1-9][0-9]{14}|[1-9][0-9]{15}|[1-9][0-9]{16}|[1-9][0-9]{17}|"
    r"[1-8][0-9]{18}|9[0-1][0-9]{17}|92[0-1][0-9]{16}|922[0-2][0-9]{15}|"
    r"9223[0-2][0-9]{14}|92233[0-6][0-9]{13}|922337[0-1][0-9]{12}|"
    r"92233720[0-2][0-9]{10}|922337203[0-5][0-9]{9}|9223372036[0-7][0-9]{8}|"
    r"92233720368[0-4][0-9]{7}|922337203685[0-3][0-9]{6}|"
    r"9223372036854[0-6][0-9]{5}|92233720368547[0-6][0-9]{4}|"
    r"922337203685477[0-4][0-9]{3}|9223372036854775[0-7][0-9]{2}|"
    r"922337203685477580[0-6]|9223372036854775807)"
)
_HEX_VALUE = r"(?:0|[1-9a-f][0-9a-f]{0,14}|[1-7][0-9a-f]{15})"
_HEX_POSITIVE = r"(?:[1-9a-f][0-9a-f]{0,14}|[1-7][0-9a-f]{15})"
LIVE_CURSOR_PATTERN = (
    rf"^(?:seq1:{_SEQ_DECIMAL}|"
    rf"attached:[A-Za-z0-9_.-]{{1,128}}:"
    rf"(?::0:0:{_HEX_VALUE}|[^:]{{1,128}}:{_HEX_POSITIVE}:{_HEX_VALUE}:{_HEX_VALUE}))$"
)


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


@dataclass(frozen=True, slots=True)
class TimelineCursor:
    """The opaque continuation for a managed inbox/CLI timeline row."""

    seq: int

    def __post_init__(self) -> None:
        _ = _bounded(self.seq, name="seq", minimum=1)

    def encode(self) -> str:
        return f"{MANAGED_CURSOR_PREFIX}:{self.seq}"

    @classmethod
    def decode(cls, value: str) -> TimelineCursor:
        _ = _bounded_text(value)
        parts = value.split(":")
        if len(parts) != 2 or parts[0] != MANAGED_CURSOR_PREFIX:
            raise ValueError("Invalid managed timeline cursor")
        return cls(_parse_int(parts[1], name="seq", minimum=1))


@dataclass(frozen=True, slots=True)
class AttachedCursor:
    """The opaque continuation for an attached home's merged timeline.

    `mmh_seq` is the inclusive upper bound of the remaining MMH page, not the
    last-seen position: a continuation returns rows at or below it. `upper` and
    `native` are the selected record's complete end and next backward offset.
    """

    binding: str
    signature: str
    upper: int
    native: int
    mmh_seq: int

    def __post_init__(self) -> None:
        if _BINDING.fullmatch(self.binding) is None:
            raise ValueError("Invalid attached Chat binding")
        _ = _bounded(self.upper, name="upper", minimum=0)
        _ = _bounded(self.native, name="native", minimum=0)
        _ = _bounded(self.mmh_seq, name="mmh_seq", minimum=0)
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
            f"{self.upper:x}:{self.native:x}:{self.mmh_seq:x}"
        )

    @classmethod
    def decode(cls, value: str) -> AttachedCursor:
        _ = _bounded_text(value)
        parts = value.split(":")
        if len(parts) != 6 or parts[0] != ATTACHED_CURSOR_PREFIX:
            raise ValueError("Invalid attached Chat cursor")
        return cls(
            parts[1],
            parts[2],
            _parse_int(parts[3], name="upper", minimum=0, base=16),
            _parse_int(parts[4], name="native", minimum=0, base=16),
            _parse_int(parts[5], name="mmh_seq", minimum=0, base=16),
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
    Field(min_length=1, max_length=MAX_TIMELINE_CURSOR_LENGTH, pattern=LIVE_CURSOR_PATTERN),
    AfterValidator(validate_timeline_cursor),
]
