from __future__ import annotations

from uuid import uuid4

import pytest

from base.api_contracts.runtime.agent.identity import (
    InvalidAgentIdentityError,
    build_agent_uuid,
    parse_agent_uuid,
    parse_display_id,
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
    assert parse_display_id(9003) == 9003
    assert parse_display_id("#9003") == 9003
    assert parse_display_id("9003") == 9003

    for bad in (0, -1, True, "", "#", "#abc", "abc"):
        with pytest.raises(InvalidAgentIdentityError):
            _ = parse_display_id(bad)
