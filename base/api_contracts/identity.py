from __future__ import annotations

from collections.abc import Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import RFC_4122, UUID

__all__ = [
    "AgentCandidate",
    "AgentDirectoryEntry",
    "AgentIdentity",
    "AgentNotFoundError",
    "AliasStatus",
    "AmbiguousAliasError",
    "AmbiguousLabelError",
    "InvalidAgentIdentityError",
    "birth_time",
    "build_agent_uuid",
    "parse_agent_uuid",
    "parse_display_id",
    "resolve_agent_target",
    "try_parse_agent_alias",
]


class InvalidAgentIdentityError(ValueError):
    pass


class AgentNotFoundError(LookupError):
    pass


class AmbiguousAliasError(LookupError):
    def __init__(self, display_id: int, candidates: tuple[AgentCandidate, ...] = ()) -> None:
        self.display_id = display_id
        self.candidates = candidates
        super().__init__(
            f"display alias #{display_id} is permanently ambiguous; specify the full UUIDv7"
        )


class AmbiguousLabelError(LookupError):
    def __init__(self, label: str, candidates: tuple[AgentCandidate, ...]) -> None:
        self.label = label
        self.candidates = candidates
        super().__init__(
            f"label {label!r} matched {len(candidates)} agents; specify a number or full UUIDv7"
        )


class AliasStatus(StrEnum):
    ACTIVE = "active"
    AMBIGUOUS_COLLISION = "ambiguous_collision"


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


@dataclass(frozen=True)
class AgentIdentity:
    agent_uuid: UUID
    display_id: int | None = None
    alias_status: AliasStatus = AliasStatus.ACTIVE

    def __post_init__(self) -> None:
        object.__setattr__(self, "agent_uuid", parse_agent_uuid(self.agent_uuid))
        if self.display_id is not None:
            object.__setattr__(self, "display_id", parse_display_id(self.display_id))
        if not isinstance(self.alias_status, AliasStatus):
            object.__setattr__(self, "alias_status", AliasStatus(self.alias_status))
        if self.display_id is None and self.alias_status is AliasStatus.AMBIGUOUS_COLLISION:
            raise InvalidAgentIdentityError("AMBIGUOUS_COLLISION requires a non-None display_id")

    @property
    def uuid_str(self) -> str:
        return str(self.agent_uuid)


@dataclass(frozen=True)
class AgentCandidate:
    agent_uuid: UUID
    display_id: int | None
    label: str | None
    machine: str
    last_active_at: datetime | None = None

    @property
    def full_uuid(self) -> str:
        return str(self.agent_uuid)


@dataclass(frozen=True)
class AgentDirectoryEntry:
    identity: AgentIdentity
    label: str | None
    machine: str
    last_active_at: datetime | None = None

    def to_candidate(self) -> AgentCandidate:
        return AgentCandidate(
            agent_uuid=self.identity.agent_uuid,
            display_id=self.identity.display_id,
            label=self.label,
            machine=self.machine,
            last_active_at=self.last_active_at,
        )


def _try_parse_uuid_target(target: UUID | str) -> UUID | None:
    if isinstance(target, UUID):
        return parse_agent_uuid(target)
    try:
        _ = UUID(target.strip())
    except ValueError:
        return None
    return parse_agent_uuid(target)


def try_parse_agent_alias(target: int | str) -> int | None:
    if isinstance(target, bool):
        raise InvalidAgentIdentityError("target must not be bool")
    if isinstance(target, int):
        return parse_display_id(target)
    stripped = target.strip()
    if stripped.startswith("#") or stripped.isdigit():
        return parse_display_id(stripped)
    return None


def _resolve_by_alias(
    alias: int,
    directory: Sequence[AgentDirectoryEntry],
    ambiguous_aliases: Set[int],
) -> UUID:
    matches = [entry for entry in directory if entry.identity.display_id == alias]
    has_collision = alias in ambiguous_aliases or any(
        entry.identity.alias_status is AliasStatus.AMBIGUOUS_COLLISION for entry in matches
    )
    if has_collision or len(matches) > 1:
        raise AmbiguousAliasError(alias, tuple(entry.to_candidate() for entry in matches))
    if not matches:
        raise AgentNotFoundError(f"no agent found for display alias #{alias}")
    return matches[0].identity.agent_uuid


def _resolve_by_label(
    label: str,
    directory: Sequence[AgentDirectoryEntry],
) -> UUID:
    matches = [entry for entry in directory if entry.label == label]
    if not matches:
        raise AgentNotFoundError(f"no agent found for label {label!r}")
    if len(matches) > 1:
        raise AmbiguousLabelError(label, tuple(entry.to_candidate() for entry in matches))
    return matches[0].identity.agent_uuid


def resolve_agent_target(
    target: UUID | int | str,
    directory: Sequence[AgentDirectoryEntry],
    *,
    ambiguous_aliases: Set[int],
) -> UUID:
    if isinstance(target, bool):
        raise InvalidAgentIdentityError("agent target must not be bool")
    if isinstance(target, str) and not target.strip():
        raise InvalidAgentIdentityError("agent target must not be empty")
    if isinstance(target, (UUID, str)):
        parsed_uuid = _try_parse_uuid_target(target)
        if parsed_uuid is not None:
            return parsed_uuid
    if isinstance(target, (int, str)):
        alias = try_parse_agent_alias(target)
        if alias is not None:
            return _resolve_by_alias(alias, directory, ambiguous_aliases)
    if not isinstance(target, str):
        raise InvalidAgentIdentityError(f"unsupported agent target: {target!r}")
    return _resolve_by_label(target, directory)
