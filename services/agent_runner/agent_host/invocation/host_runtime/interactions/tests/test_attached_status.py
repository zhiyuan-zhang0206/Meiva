from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.live_chat import agent_run_status_from_attached
from base.lm.harness.antigravity.rpc import AntigravityServer
from base.lm.harness.antigravity.trajectory import AgyInterfaceError
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AgyProviderStatus,
)

_OBJ = TypeAdapter(dict[str, object])


def _payload(status: str, steps: tuple[dict[str, object], ...] = ()) -> bytes:
    return json.dumps(
        {
            "status": status,
            "numTotalSteps": len(steps),
            "trajectory": {"steps": list(steps)},
        }
    ).encode()


def _provider(
    tmp_path: Path,
    handler: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    *,
    timeout_s: float = 8.0,
) -> tuple[AgyProviderStatus, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return (
        AgyProviderStatus(
            home_dir=tmp_path,
            environ={},
            timeout_s=timeout_s,
            server=AntigravityServer("app:1234", "fixture-ticket"),
            http_client=client,
        ),
        client,
    )


@pytest.mark.parametrize(
    ("status", "steps", "expected"),
    [
        ("CASCADE_RUN_STATUS_RUNNING", (), "running"),
        ("CASCADE_RUN_STATUS_IDLE", (), "idle"),
        (
            "CASCADE_RUN_STATUS_IDLE",
            ({"type": "CORTEX_STEP_TYPE_TOOL", "status": "CORTEX_STEP_STATUS_RUNNING"},),
            "running",
        ),
    ],
)
async def test_agy_provider_status_reads_one_trajectory(
    tmp_path: Path,
    status: str,
    steps: tuple[dict[str, object], ...],
    expected: str,
) -> None:
    reads: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/GetCascadeTrajectory")
        reads.append(str(_OBJ.validate_json(request.content)["cascadeId"]))
        return httpx.Response(200, content=_payload(status, steps))

    provider, client = _provider(tmp_path, handler)
    async with client:
        assert await provider("fixture-cascade") == expected
    assert reads == ["fixture-cascade"]


async def test_agy_provider_status_reports_unavailable_on_failed_or_timed_out_read(
    tmp_path: Path,
) -> None:
    async def failed(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.ReadTimeout("fixture timeout")

    provider, client = _provider(tmp_path, failed)
    async with client:
        assert await provider("fixture-cascade") == "unavailable"

    async def slow(request: httpx.Request) -> httpx.Response:
        del request
        await asyncio.sleep(1)
        return httpx.Response(200, content=_payload("CASCADE_RUN_STATUS_RUNNING"))

    provider, client = _provider(tmp_path, slow, timeout_s=0.01)
    async with client:
        assert await provider("fixture-cascade") == "unavailable"


async def test_agy_provider_status_fails_fast_on_unknown_status(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=_payload("CASCADE_RUN_STATUS_UNKNOWN"))

    provider, client = _provider(tmp_path, handler)
    async with client:
        with pytest.raises(AgyInterfaceError, match="unknown status"):
            _ = await provider("fixture-cascade")


def test_agent_run_status_from_attached_maps_and_rejects_unknown() -> None:
    assert agent_run_status_from_attached("running") == "running"
    assert agent_run_status_from_attached("idle") == "idling"
    assert agent_run_status_from_attached("unavailable") == "unavailable"
    with pytest.raises(ValueError, match="Unknown attached run status"):
        agent_run_status_from_attached("unknown")  # type: ignore[arg-type]
