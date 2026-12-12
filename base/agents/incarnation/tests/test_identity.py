from __future__ import annotations

import inspect
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from base.agents.incarnation.identity import (
    AgentCandidate,
    AgentDirectoryEntry,
    AgentIdentity,
    AgentNotFoundError,
    AliasStatus,
    AmbiguousAliasError,
    AmbiguousLabelError,
    InvalidAgentIdentityError,
    build_agent_uuid,
    parse_agent_uuid,
    parse_display_id,
    resolve_agent_target,
)

_RAND_A = b"\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a"
_RAND_B = b"\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a"


def test_build_agent_uuid_is_rfc9562_v7_and_time_ordered() -> None:
    u1 = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=_RAND_A)
    u2 = build_agent_uuid(timestamp_ms=1_700_000_000_001, random_bytes=_RAND_B)
    assert u1.version == 7
    assert u2.version == 7
    assert u1 < u2
    assert parse_agent_uuid(str(u1)) == u1

    with pytest.raises(InvalidAgentIdentityError, match="10 bytes"):
        _ = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=b"\x01")
    with pytest.raises(InvalidAgentIdentityError, match="48-bit"):
        _ = build_agent_uuid(timestamp_ms=-1, random_bytes=_RAND_A)


def test_parse_agent_uuid_rejects_non_v7_and_malformed() -> None:
    u = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=_RAND_A)
    with pytest.raises(InvalidAgentIdentityError, match="UUIDv7"):
        _ = parse_agent_uuid(uuid4())
    with pytest.raises(InvalidAgentIdentityError, match="invalid agent UUID"):
        _ = parse_agent_uuid("not-a-uuid")
    with pytest.raises(InvalidAgentIdentityError, match="whitespace"):
        _ = parse_agent_uuid(f" {u}")


def test_parse_display_id_accepts_hash_prefix_and_rejects_invalid() -> None:
    assert parse_display_id(9682) == 9682
    assert parse_display_id("#9003") == 9003
    assert parse_display_id("9682") == 9682

    for bad in (0, -1, True, "", "#", "#abc", "abc"):
        with pytest.raises(InvalidAgentIdentityError):
            _ = parse_display_id(bad)


def test_agent_identity_allows_unnumbered_hidden_worker_and_rejects_collision_without_alias() -> (
    None
):
    u = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=_RAND_A)
    hidden = AgentIdentity(agent_uuid=u, display_id=None)
    assert hidden.display_id is None
    assert hidden.uuid_str == str(u)

    with pytest.raises(InvalidAgentIdentityError, match="AMBIGUOUS_COLLISION"):
        _ = AgentIdentity(
            agent_uuid=u,
            display_id=None,
            alias_status=AliasStatus.AMBIGUOUS_COLLISION,
        )


def test_resolve_agent_target_routes_uuid_unique_alias_and_unique_label() -> None:
    u_numbered = build_agent_uuid(timestamp_ms=1_700_000_000_010, random_bytes=_RAND_A)
    u_hidden = build_agent_uuid(timestamp_ms=1_700_000_000_020, random_bytes=_RAND_B)
    directory = [
        AgentDirectoryEntry(
            identity=AgentIdentity(agent_uuid=u_numbered, display_id=9682),
            label="scheduler-lead",
            machine="main-mini",
            last_active_at=datetime(2026, 12, 12, 7, 0, tzinfo=UTC),
        ),
        AgentDirectoryEntry(
            identity=AgentIdentity(agent_uuid=u_hidden, display_id=None),
            label="hidden-worker",
            machine="office-mini",
        ),
    ]

    with pytest.raises(TypeError, match="ambiguous_aliases"):
        _ = inspect.signature(resolve_agent_target).bind("#9003", directory)
    assert resolve_agent_target(u_numbered, directory, ambiguous_aliases=frozenset()) == u_numbered
    assert resolve_agent_target(str(u_hidden), directory, ambiguous_aliases=frozenset()) == u_hidden
    assert resolve_agent_target(9682, directory, ambiguous_aliases=frozenset()) == u_numbered
    assert resolve_agent_target("#9003", directory, ambiguous_aliases=frozenset()) == u_numbered
    assert (
        resolve_agent_target("hidden-worker", directory, ambiguous_aliases=frozenset()) == u_hidden
    )


def test_durable_ambiguous_alias_remains_rejected_even_when_directory_filters_to_one_active() -> (
    None
):
    u1 = build_agent_uuid(timestamp_ms=1_700_000_000_010, random_bytes=_RAND_A)
    filtered_directory = [
        AgentDirectoryEntry(
            identity=AgentIdentity(agent_uuid=u1, display_id=500, alias_status=AliasStatus.ACTIVE),
            label="surviving-worker",
            machine="main-mini",
        ),
    ]

    with pytest.raises(AmbiguousAliasError, match="#500") as alias_exc:
        _ = resolve_agent_target("#500", filtered_directory, ambiguous_aliases=frozenset({500}))
    assert alias_exc.value.display_id == 500
    assert [c.agent_uuid for c in alias_exc.value.candidates] == [u1]

    with pytest.raises(AmbiguousAliasError, match="#500"):
        _ = resolve_agent_target(500, (), ambiguous_aliases=frozenset({500}))

    assert resolve_agent_target(u1, filtered_directory, ambiguous_aliases=frozenset({500})) == u1


def test_duplicate_label_candidates_are_distinguishable_within_same_millisecond() -> None:
    u1 = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=_RAND_A)
    u2 = build_agent_uuid(timestamp_ms=1_700_000_000_000, random_bytes=_RAND_B)
    directory = [
        AgentDirectoryEntry(
            identity=AgentIdentity(agent_uuid=u1, display_id=None),
            label="dup-worker",
            machine="main-mini",
        ),
        AgentDirectoryEntry(
            identity=AgentIdentity(agent_uuid=u2, display_id=None),
            label="dup-worker",
            machine="office-air",
        ),
    ]

    with pytest.raises(AmbiguousLabelError, match="matched 2 agents") as label_exc:
        _ = resolve_agent_target("dup-worker", directory, ambiguous_aliases=frozenset())
    c1, c2 = label_exc.value.candidates
    assert isinstance(c1, AgentCandidate)
    assert c1.full_uuid == str(u1)
    assert c2.full_uuid == str(u2)
    assert c1.full_uuid != c2.full_uuid

    with pytest.raises(AgentNotFoundError):
        _ = resolve_agent_target("missing-label", directory, ambiguous_aliases=frozenset())
    with pytest.raises(AgentNotFoundError):
        _ = resolve_agent_target(9999, directory, ambiguous_aliases=frozenset())


def test_non_v7_uuid_string_does_not_fall_through_to_label_lookup() -> None:
    non_v7 = uuid4()
    u_real = build_agent_uuid(timestamp_ms=1_700_000_000_010, random_bytes=_RAND_A)
    directory = [
        AgentDirectoryEntry(
            identity=AgentIdentity(agent_uuid=u_real, display_id=None),
            label=str(non_v7),
            machine="main-mini",
        ),
    ]

    with pytest.raises(InvalidAgentIdentityError, match="UUIDv7"):
        _ = resolve_agent_target(str(non_v7), directory, ambiguous_aliases=frozenset())
    with pytest.raises(InvalidAgentIdentityError, match="UUIDv7"):
        _ = resolve_agent_target(non_v7, directory, ambiguous_aliases=frozenset())
