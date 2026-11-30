# meiva:link base/lm/harness/docs/fork.md

import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg

from base.db.rows import query_one
from base.deploy.schema.forward_markers import EXTERNAL_FORK_BIRTH
from base.host.boundary.untyped import object_of


@dataclass(frozen=True)
class ForkPlacement:
    machine: str
    harness: str
    harness_configured_at: datetime | None
    transfer_revision: int | None


@dataclass(frozen=True)
class ExternalForkSource:
    placement: ForkPlacement
    locator: str


LEGACY_PROVIDER_FORK_PREFIX = "provider-fork-v1:"


def decode_legacy_provider_fork(value: str | None) -> tuple[UUID, str, str] | None:
    if value is None or not value.startswith(LEGACY_PROVIDER_FORK_PREFIX):
        return None
    match object_of(json.loads, value.removeprefix(LEGACY_PROVIDER_FORK_PREFIX)):
        case [str() as operation, str() as machine, str() as locator] if machine and locator:
            return UUID(operation), machine, locator
        case _:
            raise ValueError("invalid historical provider fork source")


@dataclass(frozen=True)
class _Marker:
    applied: bool


def external_fork_birth_applied(conn: psycopg.Connection) -> bool:
    marker = query_one(
        conn,
        _Marker,
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = %s) AS applied",
        (EXTERNAL_FORK_BIRTH,),
    )
    return marker is not None and marker.applied


def fork_placement(conn: psycopg.Connection, source_id: int) -> ForkPlacement | None:
    return query_one(
        conn,
        ForkPlacement,
        "SELECT a.machine, a.harness, a.harness_configured_at, "
        "(SELECT e.id FROM audit_events_canonical e WHERE e.agent_id = a.id AND e.event_name = 'transfer' "
        "ORDER BY e.ts DESC, e.id DESC LIMIT 1) AS transfer_revision "
        "FROM agents_meta a WHERE a.id = %s",
        (source_id,),
    )
