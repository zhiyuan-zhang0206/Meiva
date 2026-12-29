from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import RFC_4122, UUID

__all__ = [
    "AgentIdentity",
    "InvalidAgentIdentityError",
    "birth_time",
    "build_agent_uuid",
    "parse_agent_uuid",
    "parse_display_id",
    "try_parse_agent_alias",
]


class InvalidAgentIdentityError(ValueError):
    pass


def build_agent_uuid(*, timestamp_ms: int, random_bytes: bytes) -> UUID:
    if isinstance(timestamp_ms, bool) or timestamp_ms < 0 or timestamp_ms >= (1 << 48):
        raise InvalidAgentIdentityError("timestamp_ms must fit in 48-bit unsigned integer")
    if len(random_bytes) != 10:
        raise InvalidAgentIdentityError("random_bytes must be exactly 10 bytes")
    rand_a = int.from_bytes(random_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(random_bytes[2:], "big") & ((1 << 62) - 1)
    raw = (timestamp_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return UUID(int=raw)


def parse_agent_uuid(raw: UUID | str) -> UUID:
    if isinstance(raw, UUID):
        parsed = raw
    else:
        stripped = raw.strip()
        if not stripped or stripped != raw:
            raise InvalidAgentIdentityError("agent UUID must not have leading/trailing whitespace")
        try:
            parsed = UUID(stripped)
        except ValueError as exc:
            raise InvalidAgentIdentityError(f"invalid agent UUID: {raw!r}") from exc
    if parsed.version != 7 or parsed.variant != RFC_4122:
        raise InvalidAgentIdentityError(
            f"agent UUID must be RFC 9562 UUIDv7, got version={parsed.version!r}"
        )
    return parsed


def birth_time(agent: UUID) -> datetime:
    """When the Agent was born: the millisecond timestamp its UUIDv7 starts with."""
    milliseconds = parse_agent_uuid(agent).int >> 80
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)


def parse_display_id(raw: int | str) -> int:
    if isinstance(raw, bool):
        raise InvalidAgentIdentityError("display_id must be a positive integer, not bool")
    if isinstance(raw, int):
        value = raw
    else:
        token = raw.strip()
        if token.startswith("#"):
            token = token[1:]
        if not token or not token.isdigit():
            raise InvalidAgentIdentityError(f"invalid display alias: {raw!r}")
        value = int(token)
    if value <= 0:
        raise InvalidAgentIdentityError("display_id must be >= 1")
    return value


def try_parse_agent_alias(target: int | str) -> int | None:
    if isinstance(target, bool):
        raise InvalidAgentIdentityError("target must not be bool")
    if isinstance(target, int):
        return parse_display_id(target)
    stripped = target.strip()
    if stripped.startswith("#") or stripped.isdigit():
        return parse_display_id(stripped)
    return None


@dataclass(frozen=True)
class AgentIdentity:
    """The agent a process acts as, and what it may do as that agent.

    - `agent_id`: the UUID of the agent whose work this process attributes its calls to; None for
      a process with no agent (a gateway-hosted schedule).
    - `workspace`: the workspace the host registered for that agent; None in a launched script,
      which asks the host.
    - `owns_loop`: True where this process is the agent's own turn path (the exec child, a host
      turn); False in a script the agent launched, which must not compact or restart the agent
      whose identity it carries.
    - `actor`: the provenance principal of a process that acts as something other than an agent
      (`schedule:7`); None derives provenance from the agent id.
    """

    agent_id: UUID | None
    owns_loop: bool
    actor: str | None = None
    workspace: Path | None = None
