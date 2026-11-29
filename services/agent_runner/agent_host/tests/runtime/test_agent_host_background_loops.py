from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import services.agent_runner.agent_host.daemon as daemon_mod
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import snapshot_process_config
from meiva.sdk_surface.installation import Installation
from services.agent_runner.agent_host.host_beat import report_event_loop_delay


def test_dispatcher_owns_all_agent_host_background_loops(
    model_installation: Installation, tmp_path: Path
) -> None:
    loops = daemon_mod.background_loops(
        MagicMock(),
        MagicMock(),
        installation=model_installation,
        config=snapshot_process_config(),
        clock=system_clock(),
        rng=seeded_rng(),
        plugins_root=tmp_path,
        stdout_log=tmp_path / "agent-host.out.log",
    )
    try:
        assert set(loops) == {
            "plugins_watch",
            "stdout_log_rotate",
            "exec_memory_guard",
            "event_loop_delay",
            "understanding_chunks",
        }
    finally:
        for loop in loops.values():
            loop.close()


async def test_event_loop_delay_reports_a_late_wakeup(caplog: pytest.LogCaptureFixture) -> None:
    timers = ManualTimers()
    sample = asyncio.create_task(report_event_loop_delay(clock_over(timers), probe_timeout_s=5))
    try:
        with caplog.at_level(logging.WARNING, logger=daemon_mod.host_log.name):
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert caplog.records == []
            assert timers.sleeps == [2.5, 2.5]
            timers.advance(3)
            await asyncio.sleep(0)
            assert [r.getMessage() for r in caplog.records] == [
                "[agent-host] event loop resumed 3.000s behind schedule"
            ]
    finally:
        _ = sample.cancel()
        with suppress(asyncio.CancelledError):
            await sample
