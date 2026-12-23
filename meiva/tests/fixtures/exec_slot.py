"""Test-side reset of the exec-turn state slot, which production never ends: a child exits."""

from __future__ import annotations

from meiva.sdk_surface import STATE_KEY, UPDATE_KEY, meiva_module


def unbind_exec_turn() -> None:
    slots = meiva_module().__dict__
    slots.pop(STATE_KEY, None)
    slots.pop(UPDATE_KEY, None)
