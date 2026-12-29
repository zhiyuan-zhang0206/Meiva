"""Stable Agent UUIDs for fixtures and wire examples."""

from uuid import UUID


def agent_uuid(number: int) -> UUID:
    return UUID(f"01900000-0000-7000-8000-{number:012d}")
