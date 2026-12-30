"""Local Antigravity control for the one explicitly selected Cascade."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.rpc import (
    AntigravityMedia,
    AntigravityServer,
    HttpAgyConversationPort,
    read_trajectory_steps,
    read_trajectory_summaries,
)
from base.lm.harness.antigravity.task_snapshot import read_background_work, unknown_background_item
from base.lm.harness.antigravity.trajectory import (
    RunStatus,
    TrajectoryStep,
    UnknownRunStatusError,
    live_step_status,
)
from base.native_process.background_work import BackgroundItem

_log = logging.getLogger(__name__)
_STATUS_TIMEOUT = 3.0
# For steps that no read has covered yet: as many as the whole conversation holds.
_HISTORY_TIMEOUT = 30.0
_MAX_STATUS_BYTES = 32 * 1024 * 1024
_TAIL_STEP_WINDOW = 100


def _step_count(summary: Mapping[str, object]) -> int:
    raw = summary.get("stepCount", 0)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _max_started_planner_step(steps: Sequence[TrajectoryStep], step_offset: int) -> int | None:
    indices = [
        step_offset + step.index
        for step in steps
        if step.kind == "CORTEX_STEP_TYPE_PLANNER_RESPONSE"
        and (live_step_status(step.status) or step.status == "CORTEX_STEP_STATUS_DONE")
    ]
    return max(indices, default=None)


@dataclass(slots=True)
class AntigravitySession:
    cascade: str
    http: httpx.AsyncClient
    connect: Callable[[], Awaitable[AntigravityServer]]
    server: AntigravityServer | None = None
    app_data_dir: Path | None = None
    background_items: tuple[BackgroundItem, ...] = field(default=(), init=False)
    last_planner_step_index: int | None = field(default=None, init=False)
    # The message id of each step that names one, over the first `_steps_read` steps.
    _input_ids: dict[int, str] = field(default_factory=dict, init=False)
    _steps_read: int | None = field(default=None, init=False)

    def _clear_activity(self) -> None:
        self.background_items = ()
        self.last_planner_step_index = None

    async def _read_own_steps(
        self, server: AntigravityServer, tail_start: int
    ) -> tuple[int, tuple[TrajectoryStep, ...]] | None:
        """Read from the tail window, or from the first step that no read has covered.

        The first read of a process covers the whole conversation, because the record is read
        again from its start. No size limit: a limit would stop a long conversation for good.
        """
        offset = min(tail_start, self._steps_read or 0)
        timeout = _STATUS_TIMEOUT if offset == tail_start else _HISTORY_TIMEOUT
        try:
            async with asyncio.timeout(timeout):
                steps = await read_trajectory_steps(
                    server, self.cascade, step_offset=offset, timeout=timeout, client=self.http
                )
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.warning("Antigravity steps unavailable (%s)", type(error).__name__)
            return None
        ids = {index: key for index, key in self._input_ids.items() if index < offset}
        ids.update(
            (offset + step.index, step.client_message_id)
            for step in steps
            if step.client_message_id
        )
        self._input_ids, self._steps_read = ids, offset + len(steps)
        return offset, steps

    async def observe(self) -> tuple[AttachedRunStatus, Mapping[int, str] | None]:
        """The run status, and the message id by step index; None when the steps were not read."""
        try:
            if self.server is None:
                self.server = await self.connect()
            server = self.server
            async with asyncio.timeout(_STATUS_TIMEOUT):
                summaries = await read_trajectory_summaries(
                    server,
                    timeout=_STATUS_TIMEOUT,
                    client=self.http,
                    max_bytes=_MAX_STATUS_BYTES,
                )
        except UnknownRunStatusError:
            raise
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            self.server = None
            self._clear_activity()
            _log.debug("Antigravity status unavailable (%s)", type(error).__name__)
            return "unavailable", None
        summary = summaries.get(self.cascade)
        if not is_object_dict(summary):
            self._clear_activity()
            _log.debug("Antigravity cascade %s absent from trajectory summaries", self.cascade)
            return "unavailable", None
        raw_status = summary.get("status")
        if RunStatus.summary_is_running(summary):
            main_running = True
        elif RunStatus.summary_is_waiting_for_dependents(summary):
            main_running = False
        else:
            main_running = (
                RunStatus.from_wire(raw_status, source="GetAllCascadeTrajectories")
                is not RunStatus.IDLE
            )
        step_count = _step_count(summary)
        tail_start = max(0, step_count - _TAIL_STEP_WINDOW)
        ids, tail_steps, offset = None, (), 0
        if (read := await self._read_own_steps(server, tail_start)) is not None:
            offset, steps = read
            ids, tail_steps = self._input_ids, steps[tail_start - offset :]
        self.last_planner_step_index = _max_started_planner_step(tail_steps, offset)
        parent_busy = main_running or any(
            live_step_status(step.status) and not step.backgrounded for step in tail_steps
        )
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT):
                self.background_items = await read_background_work(
                    server,
                    self.cascade,
                    summaries,
                    timeout=_STATUS_TIMEOUT,
                    client=self.http,
                    app_data_dir=self.app_data_dir,
                )
        except TimeoutError:
            self.background_items = (unknown_background_item(),)
        status: AttachedRunStatus = "running" if parent_busy else "idle"
        return status, ids

    async def send(self, text: str, key: str, media: Sequence[AntigravityMedia] = ()) -> None:
        if self.server is None:
            raise RuntimeError("Antigravity app endpoint is unavailable")
        port = HttpAgyConversationPort(server=self.server, http_client=self.http, timeout_s=8)
        try:
            _ = await port.send_user_message(self.cascade, text, client_message_id=key, media=media)
        except (RuntimeError, httpx.TransportError):
            self.server = None
            raise
