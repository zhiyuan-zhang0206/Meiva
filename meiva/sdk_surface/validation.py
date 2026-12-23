"""Unified SDK argument validation — one implementation for every entry point.

LLM-generated calls routinely write a parenthesized adjacent-string group with
a trailing comma — `("line1" "line2",)` — which evaluates to a one-element
tuple. The SDK serialized it as a JSON array, and the gateway's string wire
fields rejected the call with a bare 422 (send_message). The SDK
validates its own arguments instead:

- A string-expected argument (`coerce_str`) unwraps a one-element list/tuple
  whose element is a string — the trailing-comma class. Multi-element
  sequences, sequences whose element is not a string, and any other type raise
  TypeError naming the parameter, so the mistake fails loud at the SDK
  boundary instead of as a bare 422 or a silent no-op.
- An argument that is inherently not a string (`coerce_typed`) is checked
  strictly against its declared type and never unwrapped — a one-element
  tuple for a list/int/dict parameter stays a TypeError.
"""

from __future__ import annotations

from typing import Literal, TypeGuard, overload
from uuid import UUID

from base.api_contracts.identity import (
    InvalidAgentIdentityError,
    parse_agent_uuid,
    try_parse_agent_alias,
)

from . import STATE_KEY, UPDATE_KEY, meiva_module


# meiva:note
# A `list`/`tuple` whose elements are still `object`. `isinstance(value, (list, tuple))` alone
# narrows to `list[Unknown]`, and every read of an element then trips the unknown-type rules.
def _is_sequence(value: object) -> TypeGuard[list[object] | tuple[object, ...]]:
    return isinstance(value, (list, tuple))


# meiva:note
# The string a one-element sequence of one string stands for — the trailing-comma class that made
# this module necessary (`("line1" "line2",)` is a one-element tuple). None for anything else,
# including a multi-element sequence and a sequence whose element is not a string.
def _unwrapped_string(value: object) -> str | None:
    if _is_sequence(value) and len(value) == 1 and isinstance(value[0], str):
        return value[0]
    return None


# meiva:note
# The refusal an `allow_types` argument earns when it arrived as a sequence whose elements are not
# all dicts: an all-string array is exactly the shape the gateway's string fields reject, so it is
# refused here instead of unwrapped.
def _refuse_flat_sequence(value: object, name: str, type_name: str) -> None:
    if _is_sequence(value) and not all(isinstance(part, dict) for part in value):
        raise TypeError(
            f"{name} must be a string or a list of dicts, got a "
            f"{type_name} of {type(value[0]).__name__} elements"
        )


def set_state(value: object) -> None:
    if value is None:
        raise TypeError(
            "meiva.state cannot be None; end a turn with process_context.unbind_exec_turn()"
        )
    meiva_module().__dict__[STATE_KEY] = value


def set_state_update(value: object) -> None:
    meiva_module().__dict__[UPDATE_KEY] = value


def unbind_exec_turn() -> None:
    slots = meiva_module().__dict__
    slots.pop(STATE_KEY, None)
    slots.pop(UPDATE_KEY, None)


def _type_names(expected: type | tuple[type, ...]) -> str:
    """Render a type union as an error-message phrase ("int", "int or None",
    "int, float, or str")."""
    types = expected if isinstance(expected, tuple) else (expected,)
    names = [t.__name__ for t in types]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + f" or {names[-1]}"


# meiva:note
# Normalize one string-expected argument at an `meiva.*` entry point: `str` passes through, a
# one-element `list`/`tuple` whose element is a `str` unwraps to that element (the trailing-comma
# class — the second arm of the return type, and a no-op where the parameter already admits a
# `str`), and anything else — a multi-element sequence, a sequence with a non-string element, or a
# different type — raises `TypeError` naming the parameter.
#
# `allow_types` admits a parameter's legitimate non-string forms by isinstance, without expansion
# (e.g. `schedules.at`'s datetime, `files`' os.PathLike). A sequence admitted through
# `allow_types` must be a list of dicts — the multimodal content-block shape — because an
# all-string array is exactly the shape the gateway rejects.
def coerce_str[T](
    value: T,
    name: str,
    *,
    allow_none: bool = False,
    allow_types: tuple[type, ...] = (),
) -> T | str:
    if value is None:
        if allow_none:
            return value
        raise TypeError(f"{name} must be a string, got None")
    if isinstance(value, str):
        return value
    type_name = type(value).__name__
    unwrapped = _unwrapped_string(value)
    if unwrapped is not None:
        return unwrapped
    if allow_types and isinstance(value, allow_types):
        _refuse_flat_sequence(value, name, type_name)
        return value
    raise TypeError(f"{name} must be a string, got {type_name}")


@overload
def coerce_typed(
    value: object,
    name: str,
    expected: type[bool],
    *,
    allow_none: Literal[False] = False,
) -> bool: ...


@overload
def coerce_typed(
    value: object,
    name: str,
    expected: type[int],
    *,
    allow_none: Literal[False] = False,
) -> int: ...


@overload
def coerce_typed[T](
    value: T,
    name: str,
    expected: type | tuple[type, ...],
    *,
    allow_none: bool = False,
) -> T: ...


# meiva:note
# Strictly check one argument that is inherently not a string.
#
# The declared-type union (`expected`) is checked with isinstance; a
# one-element list/tuple is NOT unwrapped here — the value must already be
# the expected type. `allow_none` marks an optional parameter.
def coerce_typed[T](
    value: T,
    name: str,
    expected: type | tuple[type, ...],
    *,
    allow_none: bool = False,
) -> T:
    if value is None:
        if allow_none:
            return value
        raise TypeError(f"{name} must be {_type_names(expected)}, got None")
    if isinstance(value, expected):
        return value
    raise TypeError(f"{name} must be {_type_names(expected)}, got {type(value).__name__}")


# meiva:note
# The agent an SDK argument names: a UUID (object or text) or an alias (number or its text).
def peer_target(value: object, name: str) -> int | UUID:
    if isinstance(value, str | UUID):
        try:
            return parse_agent_uuid(value)
        except InvalidAgentIdentityError:
            if isinstance(value, str) and (alias := try_parse_agent_alias(value)) is not None:
                return alias
            raise
    return coerce_typed(value, name, int)
