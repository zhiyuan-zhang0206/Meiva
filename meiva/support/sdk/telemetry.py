"""SDK-call events and optional per-execution tallies.

Every wrapped public SDK entry emits, including nested, external Python
and framework calls. The execution owner passes its optional full tally
explicitly; it never gates instrumentation.
Each call retains the explicit caller-identity snapshot its recorder supplied.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from uuid import UUID

from meiva.support.sdk.tally import SdkCall, SdkCallTally

# Event name written to events for each public SDK entry.
SDK_CALL_EVENT = "sdk_call"


# meiva:note
# The two fields of a caller identity that an `sdk_call` event records: the agent it is
# attributed to (None for a system caller) and the event source, "system" when absent. Any
# other key is a malformed identity, rejected rather than forwarded.
def _event_identity(identity: Mapping[str, object]) -> tuple[UUID | None, str]:
    unknown = identity.keys() - {"agent_id", "source"}
    if unknown:
        raise TypeError(f"unknown SDK caller identity fields: {sorted(unknown)}")
    agent_id = identity.get("agent_id")
    source = identity.get("source", "system")
    if agent_id is not None and not isinstance(agent_id, UUID):
        raise TypeError("SDK caller identity agent_id must be a UUID or None")
    if not isinstance(source, str):
        raise TypeError("SDK caller identity source must be a string")
    return agent_id, source


def emit(
    fn: str,
    detail: Mapping[str, object] | None = None,
    duration: float | None = None,
    *,
    target_agent_id: int | UUID | None = None,
    identity: Mapping[str, object],
) -> None:
    """Write one ``sdk_call`` event; invalid input and emitter errors propagate.
    ``detail`` is omitted from the payload when empty, so a plain call stays ``{fn}``;
    ``duration`` (seconds, measured by ``run_metered``) rides as a top-level payload
    key."""
    extra: dict[str, object] = {"fn": fn}
    if detail:
        extra["detail"] = dict(detail)
    if duration is not None:
        extra["duration"] = duration
    from base import telemetry

    agent_id, source = _event_identity(identity)
    telemetry.emit(
        "telemetry",
        SDK_CALL_EVENT,
        attributes=extra,
        agent_id=agent_id,
        source=source,
        target_agent_id=target_agent_id,
    )


# meiva:note
# The agent a call is aimed at: an `agents.*` entry whose first argument is an agent id
# (`interrupt`, `terminate`, `send_message`, ...), so the event says whom the caller acted on.
# Anything else, including `agents.spawn(prompt)`, names no target.
def _target_agent(
    fn: str, args: tuple[object, ...], kwargs: Mapping[str, object]
) -> int | UUID | None:
    if not fn.startswith("agents."):
        return None
    first = args[0] if args else kwargs.get("agent_id")
    if isinstance(first, bool):
        return None
    return first if isinstance(first, int | UUID) else None


@contextlib.contextmanager
def _measure(
    fn: str,
    target_agent_id: int | UUID | None,
    identity: Mapping[str, object],
    tally: SdkCallTally | None,
) -> Generator[None, None, None]:
    caller_identity = dict(identity)
    t0 = time.monotonic()
    primary: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if tally is not None:
            tally.add(fn)
        try:
            emit(
                fn,
                duration=time.monotonic() - t0,
                target_agent_id=target_agent_id,
                identity=caller_identity,
            )
        except BaseException as secondary:
            if primary is None:
                raise
            primary.add_note(f"SDK call {fn!r} event emission also failed: {secondary!r}")
            if hasattr(secondary, "__notes__"):
                for note in secondary.__notes__:
                    primary.add_note(note)


def run_metered[ResultT](
    fn: str,
    original: Callable[..., ResultT],
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
    *,
    identity: Mapping[str, object],
    tally: SdkCallTally | None = None,
) -> ResultT:
    """Validate each public entry before execution and retain its call-local snapshots."""
    target = _target_agent(fn, args, kwargs)
    with _measure(fn, target, identity, tally):
        return original(*args, **kwargs)


async def run_metered_async[ResultT](
    fn: str,
    original: Callable[..., Awaitable[ResultT]],
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
    *,
    identity: Mapping[str, object],
    tally: SdkCallTally | None = None,
) -> ResultT:
    """Validate when awaited, preserving cancellation."""
    target = _target_agent(fn, args, kwargs)
    with _measure(fn, target, identity, tally):
        return await original(*args, **kwargs)


# ── the wire-side counts: entry model + materialization + read-back ───────────


def tally_entries(tally: Mapping[str, int]) -> list[dict[str, object]]:
    """Materialize a recording tally as the wire list that rides the exec result:
    ``[{"method": "<ns>.<fn>", "count": N}, ...]``, sorted by descending count then
    method — the collapsed-code chip's render order (JSON dicts, one per fn)."""
    entries: list[dict[str, object]] = []
    for fn, count in sorted(tally.items(), key=lambda item: (-item[1], item[0])):
        entries.append({"method": fn, "count": count})
    return entries


__all__ = [
    "SDK_CALL_EVENT",
    "SdkCall",
    "emit",
    "run_metered",
    "run_metered_async",
    "tally_entries",
]
