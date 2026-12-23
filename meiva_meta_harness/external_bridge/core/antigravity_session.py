"""Local Antigravity control for the one explicitly selected Cascade."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.rpc import (
    AgySubagentInfo,
    AntigravityMedia,
    AntigravityServer,
    HttpAgyConversationPort,
    extract_subagents_from_summaries,
    read_trajectory_steps,
    read_trajectory_summaries,
)
from base.lm.harness.antigravity.trajectory import (
    RunStatus,
    TrajectoryStep,
    UnknownRunStatusError,
    descendant_cascade_ids,
    live_step_status,
)
from base.lm.harness.antigravity.transcript import record_paths
from base.native_process.background_work import BackgroundItem

from .antigravity_record import DescendantTranscriptTracker

_log = logging.getLogger(__name__)
_STATUS_TIMEOUT = 3.0
# For steps that no read has covered yet: as many as the whole conversation holds.
_HISTORY_TIMEOUT = 30.0
_MAX_STATUS_BYTES = 32 * 1024 * 1024
_TAIL_STEP_WINDOW = 100
_MAX_CHILD_PROBE_CONCURRENCY = 8


def _step_count(summary: Mapping[str, object]) -> int:
    raw = summary.get("stepCount", 0)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _summary_signature(summary: Mapping[str, object]) -> tuple[int, str]:
    modified = summary.get("lastModifiedTime")
    return (_step_count(summary), modified.strip() if isinstance(modified, str) else "")


def _max_started_planner_step(steps: Sequence[TrajectoryStep], step_offset: int) -> int | None:
    indices = [
        step_offset + step.index
        for step in steps
        if step.kind == "CORTEX_STEP_TYPE_PLANNER_RESPONSE"
        and (live_step_status(step.status) or step.status == "CORTEX_STEP_STATUS_DONE")
    ]
    return max(indices, default=None)


def _active_tree(subs: Sequence[AgySubagentInfo]) -> tuple[AgySubagentInfo, ...]:
    """Those doing something, and the idle ones that hold an active one below them."""
    above = {sub.parent_id for sub in subs}
    return tuple(
        sub
        for sub in subs
        if sub.running
        or sub.working
        or sub.has_live_schedule
        or sub.has_live_background
        or sub.external_id in above
    )


@dataclass(slots=True)
class AntigravitySession:
    cascade: str
    http: httpx.AsyncClient
    connect: Callable[[], Awaitable[AntigravityServer]]
    server: AntigravityServer | None = None
    list_subagents: (
        Callable[[AntigravityServer, str], Awaitable[tuple[AgySubagentInfo, ...]]] | None
    ) = None
    app_data_dir: Path | None = None
    record_root: Path | None = None
    clock: Callable[[], float] | None = None
    last_subagents: tuple[AgySubagentInfo, ...] = field(default=(), init=False)
    last_planner_step_index: int | None = field(default=None, init=False)
    # The message id of each step that names one, over the first `_steps_read` steps.
    _input_ids: dict[int, str] = field(default_factory=dict, init=False)
    _steps_read: int | None = field(default=None, init=False)
    _child_step_cache: dict[str, tuple[tuple[int, str], bool]] = field(
        default_factory=dict, init=False
    )
    _descendant_transcripts: DescendantTranscriptTracker = field(
        default_factory=DescendantTranscriptTracker, init=False
    )

    def _effective_record_root(self) -> Path | None:
        if self.record_root is not None:
            return self.record_root
        if self.app_data_dir is not None:
            return self.app_data_dir / "brain"
        return None

    def _clear_descendant_state(self) -> None:
        self.last_subagents = ()
        self.last_planner_step_index = None
        self._child_step_cache.clear()
        self._descendant_transcripts.clear()

    def _prune_caches(self, descendant_ids: tuple[str, ...]) -> None:
        keep = set(descendant_ids)
        stale_steps = [cid for cid in self._child_step_cache if cid not in keep]
        for cid in stale_steps:
            del self._child_step_cache[cid]
        self._descendant_transcripts.prune(keep)

    async def _probe_child_live_step(
        self,
        server: AntigravityServer,
        semaphore: asyncio.Semaphore,
        child_id: str,
        step_count: int,
        sig: tuple[int, str],
    ) -> bool:
        async with semaphore:
            steps = await self._try_read_tail_steps(server, step_count, cascade_id=child_id)
        if steps is None:
            previous = self._child_step_cache.get(child_id)
            return previous is not None and previous[1]
        is_live = any(live_step_status(step.status) for step in steps)
        self._child_step_cache[child_id] = (sig, is_live)
        return is_live

    def _queue_step_probe(
        self, cid: str, raw: Mapping[str, object], to_probe: list[tuple[str, int, tuple[int, str]]]
    ) -> None:
        step_count = _step_count(raw)
        if step_count <= 0:
            return
        sig = _summary_signature(raw)
        cached = self._child_step_cache.get(cid)
        # Only settled (False) entries skip RPCs; previously live entries re-probe
        # so completed steps clear promptly even if summary metadata is unchanged.
        if cached is None or cached[0] != sig or cached[1]:
            to_probe.append((cid, step_count, sig))

    async def _probe_descendant_transcript(
        self,
        cid: str,
        root: Path | None,
        now: float | None,
        extra_schedules: set[str],
        extra_backgrounds: set[str],
        work: dict[str, tuple[BackgroundItem, ...]],
    ) -> None:
        if root is None:
            return
        path, _ = record_paths(root, cid)
        has_schedule, has_background, items = await asyncio.to_thread(
            self._descendant_transcripts.probe, cid, path, now=now
        )
        work[cid] = items
        if has_schedule:
            extra_schedules.add(cid)
        if has_background:
            extra_backgrounds.add(cid)

    async def _probe_descendant_signals(
        self, server: AntigravityServer, summaries: Mapping[str, object]
    ) -> tuple[
        frozenset[str], frozenset[str], frozenset[str], dict[str, tuple[BackgroundItem, ...]]
    ]:
        descendant_ids = descendant_cascade_ids(summaries, self.cascade)
        self._prune_caches(descendant_ids)
        extra_working: set[str] = set()
        extra_schedules: set[str] = set()
        extra_backgrounds: set[str] = set()
        to_probe: list[tuple[str, int, tuple[int, str]]] = []
        root = self._effective_record_root()
        now = self.clock() if self.clock is not None else None
        work: dict[str, tuple[BackgroundItem, ...]] = {}
        for cid in descendant_ids:
            raw = summaries.get(cid)
            if not is_object_dict(raw):
                continue
            if RunStatus.summary_is_running(raw):
                _ = self._child_step_cache.pop(cid, None)
            else:
                self._queue_step_probe(cid, raw, to_probe)
            await self._probe_descendant_transcript(
                cid, root, now, extra_schedules, extra_backgrounds, work
            )
        if to_probe:
            semaphore = asyncio.Semaphore(_MAX_CHILD_PROBE_CONCURRENCY)
            outcomes = await asyncio.gather(
                *(
                    self._probe_child_live_step(server, semaphore, cid, count, sig)
                    for cid, count, sig in to_probe
                )
            )
            extra_working.update(
                cid for (cid, _, _), is_live in zip(to_probe, outcomes, strict=True) if is_live
            )
        return (
            frozenset(extra_working),
            frozenset(extra_schedules),
            frozenset(extra_backgrounds),
            work,
        )

    async def _active_subagents(
        self,
        server: AntigravityServer,
        summaries: Mapping[str, object],
        *,
        skip_rpc: bool,
    ) -> tuple[AgySubagentInfo, ...]:
        if self.list_subagents is None:
            (
                extra_working,
                extra_schedules,
                extra_backgrounds,
                work,
            ) = await self._probe_descendant_signals(server, summaries)
            try:
                found = await asyncio.to_thread(
                    extract_subagents_from_summaries,
                    summaries,
                    self.cascade,
                    app_data_dir=self.app_data_dir,
                    extra_working=extra_working,
                    extra_schedules=extra_schedules,
                    extra_backgrounds=extra_backgrounds,
                )
            except (OSError, ValueError) as error:
                _log.debug("Antigravity subagent descriptor read failed (%s)", type(error).__name__)
                found = extract_subagents_from_summaries(
                    summaries,
                    self.cascade,
                    extra_working=extra_working,
                    extra_schedules=extra_schedules,
                    extra_backgrounds=extra_backgrounds,
                )
            return _active_tree(
                tuple(replace(sub, work=work.get(sub.external_id, ())) for sub in found)
            )
        if skip_rpc:
            return self.last_subagents
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT):
                subagents = await self.list_subagents(server, self.cascade)
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.debug("Antigravity subagent status unavailable (%s)", type(error).__name__)
            return ()
        return _active_tree(subagents)

    async def _try_read_tail_steps(
        self,
        server: AntigravityServer,
        step_count: int,
        *,
        cascade_id: str,
    ) -> tuple[TrajectoryStep, ...] | None:
        if step_count <= 0:
            return ()
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT):
                return await read_trajectory_steps(
                    server,
                    cascade_id,
                    step_offset=max(0, step_count - _TAIL_STEP_WINDOW),
                    timeout=_STATUS_TIMEOUT,
                    client=self.http,
                    max_bytes=_MAX_STATUS_BYTES,
                )
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.debug(
                "Antigravity tail step probe unavailable for %s (%s)",
                cascade_id,
                type(error).__name__,
            )
            return None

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
            self._clear_descendant_state()
            _log.debug("Antigravity status unavailable (%s)", type(error).__name__)
            return "unavailable", None
        summary = summaries.get(self.cascade)
        if not is_object_dict(summary):
            self._clear_descendant_state()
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
                is RunStatus.RUNNING
            )
        step_count = _step_count(summary)
        tail_start = max(0, step_count - _TAIL_STEP_WINDOW)
        ids, tail_steps, offset = None, (), 0
        if (read := await self._read_own_steps(server, tail_start)) is not None:
            offset, steps = read
            ids, tail_steps = self._input_ids, steps[tail_start - offset :]
        self.last_planner_step_index = _max_started_planner_step(tail_steps, offset)
        parent_busy = main_running or any(live_step_status(step.status) for step in tail_steps)
        active_subagents = await self._active_subagents(server, summaries, skip_rpc=parent_busy)
        self.last_subagents = active_subagents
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
