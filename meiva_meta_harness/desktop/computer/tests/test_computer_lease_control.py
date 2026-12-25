from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from base.clock import Clock, ClockConfig
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.computer import mcp_daemon, session
from meiva_meta_harness.desktop.computer.tests.slices import (
    FakeDesktopHelper,
    computer_use_config,
    text_block,
)


class _SteppableTimers:
    def __init__(self, *, wall_start: datetime) -> None:
        self._now = 0.0
        self._wall_start = wall_start
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    def monotonic(self) -> float:
        return self._now

    def now(self) -> datetime:
        return self._wall_start + timedelta(seconds=self._now)

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    async def asleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((self._now + seconds, fut))
        await fut

    def advance(self, seconds: float) -> None:
        self._now += seconds
        pending: list[tuple[float, asyncio.Future[None]]] = []
        for deadline, fut in self._waiters:
            if fut.cancelled():
                continue
            if self._now >= deadline and not fut.done():
                fut.set_result(None)
            elif not fut.done():
                pending.append((deadline, fut))
        self._waiters = pending


def _clock_for(timers: _SteppableTimers) -> Clock:
    return Clock(ClockConfig("UTC", "UTC"), timers=timers, now=timers.now)


async def _call_ok(
    daemon: mcp_daemon.ComputerMcpDaemon,
    req_id: int,
    tool: str,
    args: dict[str, object],
    agent_id: UUID,
) -> dict[str, object]:
    resp = await daemon._dispatch(
        {"id": req_id, "method": "call_tool", "tool": tool, "args": args, "agent_id": str(agent_id)}
    )
    assert resp["ok"] is True
    res = resp["result"]
    assert is_object_dict(res)
    parsed = object_of(json.loads, text_block(res))
    assert is_object_dict(parsed)
    return parsed


async def test_default_600s_lease_and_180s_in_band_reminder(
    tmp_path: Path,
) -> None:
    agent_id = agent_uuid(7)
    timers = _SteppableTimers(wall_start=datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC))
    daemon = mcp_daemon.ComputerMcpDaemon(
        computer_use_config(computer_use_lease_s=600.0),
        str(tmp_path / "lease.sock"),
        helper=FakeDesktopHelper(),
        clock=_clock_for(timers),
        home=tmp_path,
        swiftc=None,
    )
    assert session.DEFAULT_LEASE_S == 600.0
    first_data = await _call_ok(daemon, 1, "click", {"x": 10, "y": 20}, agent_id)
    assert "lease_reminder" not in first_data
    assert daemon._state.screen.holder_ttl_s == 600.0

    timers.advance(480.0)
    second_data = await _call_ok(daemon, 2, "click", {"x": 15, "y": 25}, agent_id)
    assert second_data["lease_remaining_seconds"] == 120
    assert "acquire_control" in str(second_data["lease_reminder"])

    renewed = await _call_ok(daemon, 3, "acquire_control", {"ttl_seconds": 1200}, agent_id)
    assert (renewed["ttl_seconds"], renewed["lease_remaining_seconds"]) == (1200, 1200)
    assert renewed["lease_expires_at"] == "2026-11-22T12:28:00Z"


async def test_a_host_without_a_desktop_leaves_no_ghost_lease(tmp_path: Path) -> None:
    timers = _SteppableTimers(wall_start=datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC))
    daemon = mcp_daemon.ComputerMcpDaemon(
        computer_use_config(),
        str(tmp_path / "ghost.sock"),
        helper=None,
        clock=_clock_for(timers),
        home=tmp_path,
        swiftc=None,
    )
    for tool in ("snapshot", "acquire_control"):
        refused = await daemon._dispatch(
            {
                "id": 1,
                "method": "call_tool",
                "tool": tool,
                "args": {},
                "agent_id": str(agent_uuid(7)),
            }
        )
        assert refused["ok"] is False
        assert "no local desktop" in str(refused.get("error", ""))
        assert daemon._state.screen.holder is None
