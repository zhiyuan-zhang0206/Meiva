from __future__ import annotations

from collections.abc import Mapping

from meiva_meta_harness.harness.codex.frames import (
    INVALID_REQUEST,
    RequestParams,
    as_object,
    as_text,
)


# meiva:note
# A `turn/started` this session did not ask for names a turn the server runs on its own. Only one
# that says it is in progress is a live turn: a transcript the server replays on resume can carry
# the same notification for a turn that ended long ago, and adopting it would hold the session busy
# for a completion that never comes.
# meiva:link meiva_meta_harness/harness/docs/delivery.md
def observed_turn_name(params: RequestParams) -> str | None:
    turn = as_object(params.get("turn"))
    return as_text(turn.get("id")) if turn.get("status") == "inProgress" else None


def observed_interrupt_target(
    turn_id: str | None,
    *,
    open_turns: Mapping[str, str],
    observed: set[str],
    interrupting: set[str],
) -> str | None:
    name = next((name for name, local in open_turns.items() if local in observed), None)
    if name is None or name in interrupting:
        return None
    if turn_id is not None and open_turns[name] != turn_id:
        return None
    return name


# Codex's explicit no-active-turn refusal establishes that it did not take the steer.
def rejection_reason(code: int, message: str) -> str | None:
    if code == INVALID_REQUEST and message == "no active turn to steer":
        return f"{code}: {message}"
    return None
