from pathlib import Path

import httpx
import pytest

from gateway.http.node_status import read_owner_health


@pytest.mark.parametrize(
    ("status", "identity", "reported", "expected"),
    [
        (200, "agent_host", "ok", "responding"),
        (503, "agent_host", "degraded", "degraded"),
        (503, "agent_host", "ok", "unavailable"),
        (200, "other_host", "ok", "unavailable"),
        (302, "agent_host", "ok", "unavailable"),
    ],
)
async def test_status_requires_a_matching_local_owner_health_envelope(
    tmp_path: Path, status: int, identity: str, reported: str, expected: str
) -> None:
    expected_home = tmp_path / "approved"
    response = httpx.Response(
        status,
        json={"name": identity, "home": str(expected_home), "status": reported, "pid": 123},
    )
    assert await read_owner_health(response, expected_home) == expected
    assert await read_owner_health(response, tmp_path / "wrong") == "unavailable"


async def test_status_rejects_oversize_owner_response(tmp_path: Path) -> None:
    assert (
        await read_owner_health(
            httpx.Response(200, content=b"x" * 4500, headers={"Content-Type": "application/json"}),
            tmp_path,
        )
        == "unavailable"
    )
