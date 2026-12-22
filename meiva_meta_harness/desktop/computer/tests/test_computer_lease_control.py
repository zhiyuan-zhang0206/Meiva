from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx

from base.clock import Clock, ClockConfig
from base.host.boundary.json_values import is_object_dict
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.computer import mcp_daemon, session
from meiva_meta_harness.desktop.computer.tests.slices import (
    FakeDesktopHelper,
    computer_use_config,
    text_block,
)
from meiva_meta_harness.desktop.remote import (
    CORNER_FAILSAFE_CODE,
    RemoteTransportRouter,
    RemoteWinBridgeHelper,
)
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError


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
    parsed: object = json.loads(text_block(res))
    assert is_object_dict(parsed)
    return parsed


def _make_ssh_lease_client(remote_leases: list[dict[str, object]]) -> httpx.Client:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tool = str(body["params"]["name"])
        args = dict(body["params"]["arguments"])
        if tool == "lease_manage":
            remote_leases.append(args)
            payload: dict[str, object] = {"ok": True, "released": True}
        else:
            payload = {"ok": True}
        rpc = {
            "jsonrpc": "2.0",
            "id": body["id"],
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "isError": False,
            },
        }
        return httpx.Response(200, json=rpc)

    return httpx.Client(transport=httpx.MockTransport(mock_handler))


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
        local_machine="ubuntu",
    )
    try:
        assert session.DEFAULT_LEASE_S == 600.0
        first_data = await _call_ok(daemon, 1, "click", {"x": 10, "y": 20}, agent_id)
        assert "lease_reminder" not in first_data
        assert daemon._state_for("local").screen.holder_ttl_s == 600.0

        timers.advance(480.0)
        second_data = await _call_ok(daemon, 2, "click", {"x": 15, "y": 25}, agent_id)
        assert second_data["lease_remaining_seconds"] == 120
        assert "acquire_control" in str(second_data["lease_reminder"])
    finally:
        daemon.close()


async def test_acquire_control_syncs_local_and_ssh_ttl(
    tmp_path: Path,
) -> None:
    agent_id = agent_uuid(7)
    _ = (tmp_path / "remote_hosts.toml").write_text(
        '[hosts.win-desktop]\nos = "windows"\nlocal_port = 18792\n', encoding="utf-8"
    )
    timers = _SteppableTimers(wall_start=datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC))
    remote_leases: list[dict[str, object]] = []
    http_client = _make_ssh_lease_client(remote_leases)
    daemon = mcp_daemon.ComputerMcpDaemon(
        computer_use_config(computer_use_lease_s=600.0),
        str(tmp_path / "ssh-lease.sock"),
        helper=None,
        clock=_clock_for(timers),
        home=tmp_path,
        local_machine="ubuntu",
        remote_helper_factory=lambda _cfg, aid: RemoteWinBridgeHelper(
            "http://127.0.0.1:18792",
            holder=f"meiva-agent-{aid or 0}",
            lease_seconds=600,
            timers=timers,
            client=http_client,
        ),
    )
    try:
        d1 = await _call_ok(daemon, 1, "acquire_control", {"host": "ssh://win-desktop"}, agent_id)
        assert (d1["ttl_seconds"], d1["lease_remaining_seconds"]) == (600, 600)
        assert d1["lease_expires_at"] == "2026-11-22T12:10:00Z"
        assert (remote_leases[-1]["action"], remote_leases[-1]["ttl_seconds"]) == ("acquire", 600)

        timers.advance(300.0)
        d2 = await _call_ok(
            daemon, 2, "acquire_control", {"host": "ssh://win-desktop", "ttl_seconds": 1200}, agent_id
        )
        assert (d2["ttl_seconds"], d2["lease_remaining_seconds"]) == (1200, 1200)
        assert d2["lease_expires_at"] == "2026-11-22T12:25:00Z"
        assert (remote_leases[-1]["action"], remote_leases[-1]["ttl_seconds"]) == ("acquire", 1200)
    finally:
        daemon.close()


def test_router_namespaces_holder_by_machine_and_blocks_cross_machine_handoff(
    tmp_path: Path,
) -> None:
    _ = (tmp_path / "remote_hosts.toml").write_text(
        '[hosts.win-desktop]\nos = "windows"\nlocal_port = 18792\n', encoding="utf-8"
    )
    router: RemoteTransportRouter[RemoteWinBridgeHelper] = RemoteTransportRouter(
        clock=_clock_for(_SteppableTimers(wall_start=datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC))),
        home=tmp_path,
        local_machine="ubuntu",
    )
    helper_obj = router.ssh_helper_for("win-desktop", agent_uuid(7))
    assert isinstance(helper_obj, RemoteWinBridgeHelper)
    assert helper_obj.holder == f"meiva-ubuntu-agent-{agent_uuid(7)}"
    assert helper_obj.handoff_prefix == "meiva-ubuntu-agent-"

    remote_holder: dict[str, str] = {"holder": "meiva-main-mini-agent-9"}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        args = dict(body["params"]["arguments"])
        act = args.get("action")
        if act == "status":
            payload: dict[str, object] = {"ok": True, "lease": {"holder": remote_holder["holder"]}}
        elif act == "acquire" and not args.get("force"):
            payload = {"ok": False, "code": "DESKTOP_LEASE_HELD", "message": "held by other host"}
        else:
            remote_holder["holder"] = str(args.get("holder"))
            payload = {"ok": True, "acquired": True}
        rpc = {
            "jsonrpc": "2.0",
            "id": body["id"],
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "isError": False,
            },
        }
        return httpx.Response(200, json=rpc)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ubuntu_helper = RemoteWinBridgeHelper(
        "http://127.0.0.1:18792",
        holder="meiva-ubuntu-agent-7",
        handoff_prefix="meiva-ubuntu-agent-",
        client=client,
    )
    try:
        ubuntu_helper.acquire_remote_lease(ttl_seconds=600)
        raise AssertionError("expected DESKTOP_LEASE_HELD for another cluster host")
    except PermissionsHelperError as exc:
        assert "DESKTOP_LEASE_HELD" in str(exc)
    assert remote_holder["holder"] == "meiva-main-mini-agent-9"

    remote_holder["holder"] = "meiva-ubuntu-agent-3"
    _ = ubuntu_helper.acquire_remote_lease(ttl_seconds=600)
    assert remote_holder["holder"] == "meiva-ubuntu-agent-7"


async def test_acquire_control_renewal_releases_local_lease_on_corner_failsafe(
    tmp_path: Path,
) -> None:
    agent_id = agent_uuid(7)
    _ = (tmp_path / "remote_hosts.toml").write_text(
        '[hosts.win-desktop]\nos = "windows"\nlocal_port = 18792\n', encoding="utf-8"
    )
    timers = _SteppableTimers(wall_start=datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC))
    abort_next = {"flag": False}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload: dict[str, object] = (
            {"ok": False, "code": CORNER_FAILSAFE_CODE, "message": "cursor in corner"}
            if abort_next["flag"]
            else {"ok": True, "acquired": True}
        )
        rpc = {
            "jsonrpc": "2.0",
            "id": body["id"],
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "isError": False,
            },
        }
        return httpx.Response(200, json=rpc)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    daemon = mcp_daemon.ComputerMcpDaemon(
        computer_use_config(computer_use_lease_s=600.0),
        str(tmp_path / "renew-abort.sock"),
        helper=None,
        clock=_clock_for(timers),
        home=tmp_path,
        local_machine="ubuntu",
        remote_helper_factory=lambda _cfg, aid: RemoteWinBridgeHelper(
            "http://127.0.0.1:18792",
            holder=f"meiva-ubuntu-agent-{aid or 0}",
            handoff_prefix="meiva-ubuntu-agent-",
            timers=timers,
            client=http_client,
        ),
    )
    try:
        _ = await _call_ok(daemon, 1, "acquire_control", {"host": "ssh://win-desktop"}, agent_id)
        st = daemon._state_for("ssh://win-desktop")
        assert st.screen.holder == agent_id

        abort_next["flag"] = True
        renew = await daemon._dispatch(
            {
                "id": 2,
                "method": "call_tool",
                "tool": "acquire_control",
                "args": {"host": "ssh://win-desktop", "ttl_seconds": 1200},
                "agent_id": str(agent_id),
            }
        )
        assert renew["ok"] is False
        assert CORNER_FAILSAFE_CODE in str(renew.get("error", ""))
        assert st.screen.holder is None
    finally:
        daemon.close()


async def test_headless_local_and_unreachable_ssh_leave_no_ghost_lease(
    tmp_path: Path,
) -> None:
    agent_id = agent_uuid(7)
    _ = (tmp_path / "remote_hosts.toml").write_text(
        '[hosts.win-desktop]\nos = "windows"\nlocal_port = 18792\n', encoding="utf-8"
    )
    timers = _SteppableTimers(wall_start=datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC))

    def broken_factory(_cfg: object, _aid: UUID | None) -> RemoteWinBridgeHelper:
        raise PermissionsHelperError("ssh tunnel unreachable")

    daemon = mcp_daemon.ComputerMcpDaemon(
        computer_use_config(computer_use_lease_s=600.0),
        str(tmp_path / "ghost.sock"),
        helper=None,
        clock=_clock_for(timers),
        home=tmp_path,
        local_machine="ubuntu",
        remote_helper_factory=broken_factory,
    )
    try:
        local_err = await daemon._dispatch(
            {
                "id": 1,
                "method": "call_tool",
                "tool": "snapshot",
                "args": {},
                "agent_id": str(agent_id),
            }
        )
        assert local_err["ok"] is False
        assert daemon._state_for("local").screen.holder is None

        ssh_err = await daemon._dispatch(
            {
                "id": 2,
                "method": "call_tool",
                "tool": "snapshot",
                "args": {"host": "ssh://win-desktop"},
                "agent_id": str(agent_id),
            }
        )
        assert ssh_err["ok"] is False
        assert daemon._state_for("ssh://win-desktop").screen.holder is None
    finally:
        daemon.close()
