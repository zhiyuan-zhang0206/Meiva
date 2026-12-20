from __future__ import annotations

import asyncio
import json
import stat
import tempfile
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from base.api_contracts.host.status import ComputerDaemonStatus
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.env.agent_env import COMPUTER_MCP_SOCKET_ENV
from meiva_meta_harness.desktop.computer import mcp_daemon, mcp_wrapper
from meiva_meta_harness.desktop.computer.config import ComputerUseConfig
from meiva_meta_harness.desktop.computer.execute import DesktopHelper
from meiva_meta_harness.desktop.computer.sqlite_audit import SqliteAuditStore, audit_db_path


class _FakeHelper:
    def __init__(self) -> None:
        self.clicks: list[tuple[float, float]] = []

    def screen_size(self, **_kw: object) -> dict[str, object]:
        return {"w": 1440, "h": 900, "scale": 2.0}

    def frontmost_app(self, **_kw: object) -> dict[str, object]:
        return {"app": "Finder"}

    def click(self, x: float, y: float, **kw: object) -> dict[str, object]:
        self.clicks.append((x, y))
        return {"clicked": {"x": x, "y": y}, "double": bool(kw.get("double"))}

    def mouse_release_all(self, **_kw: object) -> dict[str, object]:
        return {"released": []}

    def indicator_stop(self, **_kw: object) -> dict[str, object]:
        return {"ok": True}


def _config() -> ComputerUseConfig:
    return ComputerUseConfig(
        computer_use_lease_s=60.0,
        computer_use_queue_timeout_s=5.0,
        computer_use_session_idle_s=10.0,
        computer_use_loop_stall_s=30.0,
        computer_use_shutdown_drain_s=2.0,
    )


def test_parse_args_accepts_home_and_socket(tmp_path: Path) -> None:
    home = tmp_path / "node-home"
    sock = tmp_path / "custom.sock"
    args = mcp_daemon.parse_args(
        ["--meiva-home", str(home), "--socket", str(sock), "--machine-name", "desk"]
    )
    assert args.home == home
    assert args.socket == sock


def test_sqlite_audit_store_creates_0600_ledger_and_records_events(tmp_path: Path) -> None:
    db_file = audit_db_path(tmp_path)
    store = SqliteAuditStore(db_file, darwin=False)
    try:
        assert db_file.exists()
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
        t0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
        row_id = store.record(
            "computer_action",
            42,
            {"action": "click", "outcome": "ok", "coords": "100,200"},
            now=t0,
        )
        assert row_id >= 1
        events = store.list_events(event_type="computer_action", agent_id=42)
        assert len(events) == 1
        assert events[0]["event_type"] == "computer_action"
        assert events[0]["agent_id"] == 42
        assert events[0]["payload"] == {"action": "click", "outcome": "ok", "coords": "100,200"}
    finally:
        store.close()


async def _send_json(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    payload: dict[str, object],
) -> dict[str, object]:
    writer.write((json.dumps(payload) + "\n").encode())
    await writer.drain()
    line = await reader.readline()
    return cast(dict[str, object], json.loads(line))


@pytest.mark.asyncio
async def test_pg_free_computer_daemon_audits_actions_and_task_sessions_over_socket() -> None:
    with tempfile.TemporaryDirectory(prefix="mh-c-", dir="/tmp") as td:
        home = Path(td)
        sock = home / "run" / "computer-mcp.sock"
        sock.parent.mkdir(parents=True, exist_ok=True)
        now_box = [datetime(2026, 12, 14, 12, 0, tzinfo=UTC)]
        clock = Clock(
            ClockConfig(timezone="UTC", authoritative_timezone="UTC"),
            timers=SYSTEM_TIMERS,
            now=lambda: now_box[0],
        )
        helper = _FakeHelper()
        store = SqliteAuditStore(audit_db_path(home), darwin=False)
        daemon = mcp_daemon.ComputerMcpDaemon(
            _config(),
            str(sock),
            helper=cast(DesktopHelper, helper),
            clock=clock,
            home=home,
            audit_store=store,
        )
        server = await asyncio.start_unix_server(daemon.handle, path=str(sock))
        try:
            reader, writer = await asyncio.open_unix_connection(path=str(sock))
            try:
                assert (await _send_json(reader, writer, {"id": 1, "method": "ping"}))["ok"] is True
                first = await _send_json(
                    reader,
                    writer,
                    {
                        "id": 2,
                        "method": "call_tool",
                        "tool": "click",
                        "args": {"x": 200, "y": 400, "task_id": 7},
                        "agent_id": 101,
                    },
                )
                assert first["ok"] is True
                assert len(helper.clicks) == 1

                now_box[0] = datetime(2026, 12, 14, 12, 0, tzinfo=UTC) + timedelta(seconds=30)
                second = await _send_json(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "call_tool",
                        "tool": "click",
                        "args": {"x": 300, "y": 500, "task_id": 8},
                        "agent_id": 101,
                    },
                )
                assert second["ok"] is True

                status = await _send_json(reader, writer, {"id": 4, "method": "status"})
                assert status["ok"] is True
                daemon_status = ComputerDaemonStatus.model_validate(status["result"])
                assert daemon_status.holder == 101
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

            resolved = mcp_wrapper.direct_socket_path(
                mcp_wrapper.parse_args([]), {COMPUTER_MCP_SOCKET_ENV: str(sock)}
            )
            assert resolved == sock
            link = mcp_wrapper.ReconnectingSocketLink(
                sock=str(sock), timeout_reader=lambda: 5.0, agent_id=101
            )
            try:
                listed = await link.request({"method": "list_tools"})
                assert isinstance(listed, list)
            finally:
                link.close()
        finally:
            server.close()
            await server.wait_closed()
            daemon.close()

        events = store.list_events(agent_id=101)
        types = [e["event_type"] for e in events]
        assert "computer_session_start" in types
        assert "computer_session_end" in types
        assert types.count("computer_action") == 2
        assert stat.S_IMODE(audit_db_path(home).stat().st_mode) == 0o600
