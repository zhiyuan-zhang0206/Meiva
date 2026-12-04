from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from os import DirEntry, scandir
from pathlib import Path

from agent.llm.user_delivery import capture_keyed_items
from agent.runtime.external.harness_overlay import LiveOverlay
from agent.runtime.external.output_evidence import RECORD_OUTPUT_SCAN_BYTES, scan_output_keys
from base.agents.context import MeivaContext
from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.project import (
    Projected,
    ProjectedItem,
    RecordProjector,
    with_record_identity,
)
from base.agents.history.transcript_timeline.record import fork_floor
from base.agents.history.transcript_timeline.record.harness import (
    entry_reader,
    input_wire_ids,
    record_file,
    record_location,
    reply_key,
    session_file,
    wire_id,
)
from base.agents.history.transcript_timeline.record.read import (
    needs_native_timing_refresh,
    read_anchored_reply,
    read_window,
    reasoning_refresh,
)
from base.agents.history.transcript_timeline.sent import (
    DELIVERABLE_KINDS,
    load_sent_rows,
    sent_inputs,
)
from base.agents.messages.harness_input_key import recorded_input_key
from base.agents.messages.inbound import InboundKind
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import query_all
from base.events.live.projection import InboundCommitted, TimelineSnapshot
from base.events.live.publisher import AgentEventPublisher
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import (
    BridgeEvent,
    ToolResult,
    ToolUse,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.engine import HarnessTurn, TimingRefreshing
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.entries import AgentText, HumanInput
from base.lm.harness.session.transcript.record_file import (
    FileRow,
    RecordFile,
    UnreadRows,
)
from base.log import logger
from base.paths import harness_sessions_dir, workspace_dir

# meiva:note
# The timeline of a Claude Code, Codex or Antigravity agent's turn while it runs. The CLI's events say only that something new happened; what
# happened is read from the CLI's own record file, which is the one source of the timeline. A signal marks the sink
# dirty, and after `DEBOUNCE_SECONDS` the bytes appended since the last read are projected with the same function a
# cold read uses and published as a `TimelineSnapshot`: item ids are the rows' byte offsets, so a page that has read
# the same rows over HTTP merges the snapshot by id and a repeated publication changes nothing. A read costs the new
# bytes: the sink keeps, in memory only, the offset it has read to, the projector with the open turn and the calls
# that wait for a result, and the ids it has announced; none of it is stored, and a sink that starts over (a new
# process, a new invocation) begins at the start of the record's last turn, so what was shown before is shown again
# and left to the page to merge. Each snapshot carries the item published last as its first item (the page merges
# by id, and a snapshot that continues what the page holds is never read as a gap in it) and every call still
# running (a page drops a running item a snapshot does not mention).
# What the sink delivers: the replies of the items it projects, once each. A reply's publication key is the CLI's own id
# of the row that holds it (`harness:claude:<row uuid>`, `harness:codex:<message id>`), the same however often and from wherever it is read, so a
# repeated read, a restart and a replay never publish it twice. A reply read from before this sink began is offered
# again (a crash may have ended the process before it was delivered) when an earlier reply in the same record
# has an exact canonical publication key. Otherwise delivery starts at the initial record boundary. A turn's end is waited for in the record (`finish`), the turn's
# closing row, for at most `END_WAIT_SECONDS` (strictly below `TIMELINE_DRAIN_SECONDS` so a deadline finishes before drain cancellation), only when this harness writes a closing row for that outcome (Antigravity writes `ERROR_MESSAGE` on failures only; Claude writes `TurnEnd`/`Interrupt`; Codex writes all three). A reply the sink could not
# deliver (a database error in `_deliver`) is not retried by the sink, the read position having moved on: the next
# invocation reads the record's last turn again and delivers it by key. A row of a kind the parser does not know is
# said once per kind by this sink (its own `UnreadRows`), so once per turn at most.
# meiva:link agent/graph/docs/harness-turn.md

DEBOUNCE_SECONDS = 0.5
RECORD_POLL_SECONDS = 1.0
END_WAIT_SECONDS = 1.5
END_POLL_SECONDS = 0.25


# meiva:note
# One inbound row as `_child_db_input_keys` reads it: the columns it selects, named as they are.
# `payload` is the jsonb the producer wrote, narrowed where it is used.
@dataclass(frozen=True)
class _InboundKeyRow:
    id: int
    kind: str
    payload: object


@dataclass(frozen=True)
class _PublicationKeyRow:
    source_key: str


type SessionFileLookup = Callable[[str, Mapping[str, str], Path, str], Path | None]
type ScanDirectory = Callable[[Path], AbstractContextManager[Iterator[DirEntry[str]]]]


def _check_rollout_directories(directory: Path, levels: int, scan_directory: ScanDirectory) -> None:
    try:
        with scan_directory(directory) as children:
            if levels == 0:
                _ = next(children, None)
                return
            for child in children:
                if child.is_dir():
                    _check_rollout_directories(Path(child.path), levels - 1, scan_directory)
    except (FileNotFoundError, NotADirectoryError):
        return


class ReadTimelineSink:
    def __init__(
        self,
        ctx: MeivaContext,
        agent_id: int,
        publisher: AgentEventPublisher,
        *,
        non_human_wake: bool,
        session_id: Callable[[], str | None],
        poll_seconds: float = RECORD_POLL_SECONDS,
        debounce_seconds: float = DEBOUNCE_SECONDS,
        request_timing_refresh: Callable[[], None] | None = None,
        find_session_file: SessionFileLookup = session_file,
        scan_directory: ScanDirectory = scandir,
    ) -> None:
        self._ctx, self._agent_id, self._publisher = ctx, agent_id, publisher
        self._non_human_wake, self._session_id = non_human_wake, session_id
        self._find_session_file, self._scan_directory = find_session_file, scan_directory
        self._poll_seconds, self._debounce_seconds = poll_seconds, debounce_seconds
        if request_timing_refresh is None and isinstance(ctx.harness_bridge, TimingRefreshing):
            request_timing_refresh = ctx.harness_bridge.request_timing_refresh
        self._request_timing_refresh = request_timing_refresh
        self._harness = ctx.harness.value
        mode = ctx.require_agent().prompt.user_delivery_mode
        self._policy = ReplyPolicy(explicit_visibility=mode == "prefix", delivery_mode=mode)
        self._overlay = LiveOverlay(
            publisher.emit,
            agent_id,
            non_human_wake=lambda: self._non_human_wake,
            explicit_visibility=self._policy.explicit_visibility,
            delivery_mode=UserDeliveryMode(mode),
        )
        self._timing_revision: int | None = None
        self._timing_start: int | None = None
        self._timing_needed, self._warned = False, False
        self._projector = RecordProjector(
            policy=self._policy,
            render_tool=format_tool_use,
            wire_id=lambda key: wire_id(self._harness, key),
        )
        self._file: RecordFile | None = None
        self._from: int | None = None
        self._unread = UnreadRows()
        self._parser = entry_reader(self._harness, self._unread)
        self._last: ProjectedItem | None = None
        self._announced: set[int] = set()
        self._committed_emitted: set[int] = set()
        self._dirty, self._busy = asyncio.Event(), asyncio.Lock()
        self._closed_turns, self._finished_turns = 0, 0
        self._history_end: int | None = None
        self._startup_readable = False
        self._seen_stat: tuple[int, ...] | None = None
        if ctx.flush_external_timeline is None:
            with self._log_projection_failure():
                self._snapshot_start()
        self._floor: int | None = None
        self._input_keys: list[str] = []
        self._fork_source_loaded = False
        self._fork_source_id: int | None = None
        self._fork_floor: int | None = None
        self._fork_floor_loaded = False
        self._parent_uuids_loaded = False
        self._parent_uuids: frozenset[str] | None = None

    def note_input_keys(self, keys: Sequence[str]) -> None:
        for key in keys:
            if key and key not in self._input_keys:
                self._input_keys.append(key)

    # meiva:note
    # The adapter's anchored wake also offers its prior reply for publication under
    # the same key a later record read will use.
    async def on_event(self, event: BridgeEvent) -> None:
        if isinstance(event, (ToolUse, ToolResult)) and event.parent_tool_use_id is not None:
            return
        with self._log_projection_failure():
            if self._ctx.observe_external_timeline is not None:
                completed = await self._ctx.observe_external_timeline(event, self._session_id())
                if self._ctx.flush_external_timeline is not None:
                    if completed:
                        self._dirty.set()
                    return
            self._overlay.on_event(event)
        if isinstance(event, TurnStarted) and event.origin is TurnOrigin.HARNESS:
            await self._read_logged(anchor=event)
        self._dirty.set()

    async def record_control(self, text: str, *, error: bool = False) -> None:
        logger.warning(
            "a harness control event the record does not show: {text}",
            event="harness_control_not_shown",
            agent_id=self._agent_id,
            text=text,
            error=error,
        )

    def inbound_committed(self, *, human_input: bool = False, cleared: Sequence[int] = ()) -> None:
        if human_input:
            self._non_human_wake = False
        for inbound_id in cleared:
            self._emit_inbound_committed(inbound_id)
        self._dirty.set()

    # meiva:note
    # Stdout events mark `_dirty` immediately; the bounded timeout fallback checks only cheap
    # `os.stat()` metadata on the record file (and timing sidecar) so a CLI that writes completed
    # rows to disk while stdout is silent (such as Antigravity reactive-IDLE with RPC steer) still
    # reaches SSE and publications without reading the file or opening the database when idle.
    async def flush_text(self) -> None:
        if self._ctx.flush_external_timeline is not None:
            await self._watch_host_record(self._ctx.flush_external_timeline)
            return
        while True:
            try:
                _ = await asyncio.wait_for(self._dirty.wait(), timeout=self._poll_seconds)
            except TimeoutError:
                with self._log_projection_failure():
                    if await asyncio.to_thread(self._has_disk_change):
                        self._dirty.clear()
                        await self._read()
                continue
            await asyncio.sleep(self._debounce_seconds)
            self._dirty.clear()
            await self._read_logged()

    async def _watch_host_record(self, flush: Callable[[], Awaitable[bool]]) -> None:
        while True:
            try:
                _ = await asyncio.wait_for(self._dirty.wait(), timeout=self._poll_seconds)
            except TimeoutError:
                requested = False
            else:
                self._dirty.clear()
                requested = True
            with self._log_projection_failure():
                signature = await asyncio.to_thread(self._watch_signature)
                if requested or (signature is not None and signature != self._seen_stat):
                    self._seen_stat = signature if await flush() else None

    def _watch_signature(self) -> tuple[int, ...] | None:
        file = self._resolve()
        return file.watch_signature() if file is not None else None

    def _has_disk_change(self) -> bool:
        current = self._watch_signature()
        return current is not None and current != self._seen_stat

    def _expects_closing_row(
        self, turns: Sequence[HarnessTurn], *, interrupted: bool, error: str | None
    ) -> bool:
        if self._harness == Harness.ANTIGRAVITY.value:
            return error is not None
        if self._harness == Harness.CLAUDE_CODE.value:
            return bool(turns) or interrupted
        return bool(turns) or interrupted or error is not None

    async def finish(
        self,
        turns: Sequence[HarnessTurn] = (),
        *,
        interrupted: bool = False,
        error: str | None = None,
        input_keys: Sequence[str] = (),
    ) -> None:
        self.note_input_keys(input_keys)
        clock = self._ctx.require_clock()
        deadline = clock.monotonic() + END_WAIT_SECONDS
        if (flush := self._ctx.flush_external_timeline) is not None:
            while (remaining := deadline - clock.monotonic()) > 0:
                try:
                    async with asyncio.timeout(remaining):
                        if await flush():
                            return
                except TimeoutError:
                    logger.warning(
                        "Finished-turn record flush timed out for agent {}", self._agent_id
                    )
                    return
                await clock.asleep(min(END_POLL_SECONDS, remaining))
            return
        wait = self._expects_closing_row(turns, interrupted=interrupted, error=error)
        if wait:
            self._finished_turns += len(turns) if turns else 1
        target = self._finished_turns
        try:
            while True:
                await self._read_logged()
                if not wait or self._closed_turns >= target:
                    return
                if (remaining := deadline - clock.monotonic()) <= 0:
                    return
                await clock.asleep(min(END_POLL_SECONDS, remaining))
        finally:
            with self._log_projection_failure():
                self._publish_retired(self._overlay.retire_all(), self._from or 0)

    async def _read_logged(self, *, anchor: TurnStarted | None = None) -> None:
        with self._log_projection_failure():
            if anchor is None:
                await self._read()
            else:
                await self._deliver_anchored_reply(anchor)

    # meiva:note
    # The foreground owns the turn verdict. Failed projections are observed here
    # so the event reader and host-exit handling keep their original outcome.
    @contextmanager
    def _log_projection_failure(self) -> Generator[None]:
        try:
            yield
        except Exception:
            logger.opt(exception=True).warning(
                "could not update the live timeline from the harness",
                event="harness_live_timeline_failed",
                agent_id=self._agent_id,
            )

    async def _read(self) -> None:
        needs_timing = False
        async with self._busy:
            projected, end = await asyncio.to_thread(self._project_new)
            needs_timing, self._timing_needed = self._timing_needed, False
            if projected is None:
                await self._refresh_timing(end)
                self._warn_unfound()
            else:
                self._closed_turns += self._invocation_closures(projected)
                self._publish(projected, end)
                await self._deliver(projected.items)
                await self._refresh_timing(end)
        if needs_timing and self._request_timing_refresh is not None:
            self._request_timing_refresh()

    def _invocation_closures(self, projected: Projected) -> int:
        if self._history_end is None or not projected.closed_turn_offsets:
            return projected.turns_closed
        return sum(offset >= self._history_end for offset in projected.closed_turn_offsets)

    # meiva:note
    # Timing facts revise only reasoning items, with their existing row IDs. This projector gets
    # no text, inputs, tools or delivery calls, so a revision cannot republish a user's reply.
    # meiva:link base/lm/harness/antigravity/docs/antigravity.md
    async def _refresh_timing(self, end: int) -> None:
        file = self._file
        if file is None or self._timing_start is None:
            return
        revision = await asyncio.to_thread(file.revision)
        previous = self._timing_revision
        if previous is None:
            self._timing_revision = revision
            return
        if previous == revision:
            return
        updated = await asyncio.to_thread(
            reasoning_refresh,
            file,
            harness=self._harness,
            start=self._timing_start,
            policy=self._policy,
            render_tool=format_tool_use,
            unread=self._unread,
        )
        if updated.items:
            self._publisher.emit(
                TimelineSnapshot(
                    agent_id=self._agent_id,
                    items=[item.item.model_dump() for item in updated.items],
                    msg_count=end,
                ).model_dump_json()
            )

        self._timing_revision = revision

    def _warn_unfound(self) -> None:
        if self._file is None and not self._warned:
            self._warned = True
            logger.warning(
                "the harness is running but its record file was not found; nothing of this turn reaches the "
                "timeline or the user until it is",
                event="harness_record_not_found",
                agent_id=self._agent_id,
            )

    # meiva:note
    # The new rows as a projection, and where they end; nothing when there is no file or nothing new.
    # Sample supplemental facts before reading rows: a commit during later delivery must still
    # differ from the revision that produced the first projection.
    def _project_new(self) -> tuple[Projected | None, int]:
        self._timing_needed = False
        file = self._resolve()
        if file is None:
            return None, 0
        seen = file.watch_signature()
        if not self._ensure_fork_floor(file):
            self._seen_stat = seen
            return None, file.complete_end()
        start = self._from if self._from is not None else self._turn_start(file)
        start = max(start, self._fork_floor or 0)
        if self._timing_start is None:
            self._parser = entry_reader(self._harness, self._unread, file=file, start=start)
            self._timing_start = start
        if self._timing_revision is None:
            self._timing_revision = file.revision()
        block = file.rows_after(start)
        self._from = block.end
        if not block.rows:
            self._seen_stat = seen
            return None, block.end
        self._timing_needed = needs_native_timing_refresh(self._harness, block.rows)
        self._register_sent(block.rows)
        entries = self._parser.entries(block.rows)
        if self._history_end is None:
            current = {wire_id(self._harness, key) for key in self._input_keys}
            self._history_end = min(
                (
                    entry.order.seq
                    for entry in entries
                    if isinstance(entry, HumanInput) and entry.wire_id in current
                ),
                default=None,
            )
        projected = self._projector.feed(
            entries, tail=self._parser.pending_calls, release_held=False
        )
        self._seen_stat = seen
        return projected, block.end

    def _turn_start(self, file: RecordFile) -> int:
        window = read_window(
            file,
            harness=self._harness,
            limit=1,
            before=None,
            policy=ReplyPolicy(explicit_visibility=False, delivery_mode=None),
            render_tool=format_tool_use,
            load_sent=lambda _until, _wanted: {},
            unread=self._unread,
        )
        return window.turn_start if window.turn_start is not None else 0

    # meiva:note
    # The inbox is asked only when the new rows hold a person's input (a user row that is not a tool result, or an absorbed
    # message): a read of an assistant's rows and tool results opens no connection.
    def _register_sent(self, rows: Sequence[FileRow]) -> None:
        wanted = input_wire_ids(self._harness, rows)
        if not wanted:
            return
        with self._ctx.require_db().connect() as conn:
            found = sent_inputs(
                load_sent_rows(
                    conn,
                    self._agent_id,
                    until=max(row.stamp for row in wanted.values()),
                    wanted=wanted,
                    wire_id=lambda key: wire_id(self._harness, key),
                ).rows
            )
        for key, items in found.items():
            if not self._projector.knows(key):
                fresh = [
                    item
                    for item in items
                    if item.inbound_id is None or item.inbound_id not in self._announced
                ]
                self._projector.register(key, fresh)

    def _resolve(self) -> RecordFile | None:
        if self._file is not None:
            return self._file
        if (sid := self._session_id()) is None:
            return None
        workspace = workspace_dir(self._agent_id, home=self._ctx.require_meiva_home())
        path = self._find_session_file(self._harness, self._ctx.require_environ(), workspace, sid)
        if path is None:
            return None
        self._file = record_file(self._harness, path)
        return self._file

    # meiva:note
    # Snapshot the old history before any input is delivered. When the record
    # cannot be opened, its size is a conservative upper bound on the old
    # complete rows. A failed lookup leaves the publication boundary unknown.
    # Codex's glob skips inaccessible directories, so a miss for a known session
    # is evidence of absence only after checking the sessions/YYYY/MM/DD search.
    def _snapshot_start(self) -> None:
        file = self._resolve()
        if file is None and self._harness == Harness.CODEX.value and self._session_id() is not None:
            workspace = workspace_dir(self._agent_id, home=self._ctx.require_meiva_home())
            sessions = record_location(self._harness, self._ctx.require_environ(), workspace)
            _check_rollout_directories(Path(sessions), 3, self._scan_directory)
            file = self._resolve()
        if file is None:
            self._history_end = 0
            return
        self._history_end = file.size()
        self._history_end = file.complete_end()
        self._startup_readable = True
        self._seen_stat = file.watch_signature()

    def _publish(self, projected: Projected, end: int) -> None:
        shown = {item.item.item_id for item in projected.items}
        running = [item for item in projected.pending if item.item.item_id not in shown]
        sent = [*projected.items, *running]
        retires = self._overlay.superseded(projected.items)
        if not sent:
            self._publish_retired(retires, end)
            return
        carried = [] if self._last is None else [self._last]
        self._publisher.emit(
            TimelineSnapshot(
                agent_id=self._agent_id,
                items=[self._published(item).model_dump() for item in (*carried, *sent)],
                msg_count=end,
                retires=retires,
            ).model_dump_json()
        )
        self._last = max((*carried, *sent), key=lambda item: item.offset)
        self._emit_committed_inbounds(sent)

    def _published(self, projected: ProjectedItem) -> TimelineItem:
        session = self._session_id()
        if session is None:
            return projected.item
        item = with_record_identity(
            projected.item,
            agent_id=self._agent_id,
            harness=self._harness,
            session=session,
            offset=projected.offset,
            entry_key=projected.key,
        )
        if item.kind == "agent_chat":
            key = reply_key(self._harness, projected.key, session)
            return item.model_copy(update={"publication_key": key})
        return item

    def _publish_retired(self, retires: list[str], end: int) -> None:
        if retires:
            snap = TimelineSnapshot(
                agent_id=self._agent_id, items=[], msg_count=end, retires=retires
            )
            self._publisher.emit(snap.model_dump_json())

    def _emit_inbound_committed(self, inbound: int) -> None:
        if inbound not in self._committed_emitted:
            self._committed_emitted.add(inbound)
            payload = InboundCommitted(agent_id=self._agent_id, inbound_id=inbound)
            self._publisher.emit(payload.model_dump_json())

    def _emit_committed_inbounds(self, sent: Sequence[ProjectedItem]) -> None:
        for entry in sent:
            inbound = entry.item.inbound_id
            if entry.item.kind != "inbound_chat" or inbound is None or inbound in self._announced:
                continue
            self._announced.add(inbound)
            self._emit_inbound_committed(inbound)

    async def _deliver_anchored_reply(self, event: TurnStarted) -> None:
        start, reply = event.record_start, event.record_reply
        if start is None or reply is None:
            return
        async with self._busy:
            self._from = start if self._from is None else self._from
            file = self._resolve()
            if file is None:
                return
            projected = await asyncio.to_thread(
                read_anchored_reply,
                file,
                reply,
                harness=self._harness,
                policy=self._policy,
                render_tool=format_tool_use,
                unread=self._unread,
            )
            self._publish(projected, file.complete_end())
            await self._deliver(projected.items, anchored=True)

    async def _deliver(self, items: Sequence[ProjectedItem], *, anchored: bool = False) -> None:
        floor = self._fork_floor or 0 if anchored else await self._delivery_floor()
        if floor is None:
            return
        replies = [
            (reply_key(self._harness, item.key, self._session_id()), item.item)
            for item in items
            if item.item.kind == "agent_chat" and item.offset >= floor
        ]
        if replies:
            await capture_keyed_items(self._ctx, self._agent_id, replies, tolerate_conflicts=True)

    # meiva:note
    # Only an exact publication key in the initial bytes of this same record
    # can authorize replay before a readable start. A degraded start keeps its
    # initial size or waits for a row matching an input sent by this invocation.
    async def _delivery_floor(self) -> int | None:
        if self._floor is None:
            base = self._history_end
            if base is None:
                return None
            if base and self._startup_readable and self._file is not None:
                base = await asyncio.to_thread(self._published_floor, self._file, base)
            self._floor = base
        return max(self._floor, self._fork_floor or 0)

    def _published_floor(self, file: RecordFile, start: int) -> int:
        block = file.rows_before(start)
        parser = entry_reader(self._harness, self._unread)
        session = self._session_id()
        offsets = {
            reply_key(self._harness, entry.key, session): entry.order.seq
            for entry in parser.entries(block.rows)
            if isinstance(entry, AgentText)
        }
        if not offsets:
            return start
        with self._ctx.require_db().connect() as conn:
            rows = query_all(
                conn,
                _PublicationKeyRow,
                "SELECT source_key FROM agent_publications WHERE agent_id=%s AND source_key=ANY(%s)",
                (self._agent_id, list(offsets)),
            )
        return max((offsets[row.source_key] for row in rows), default=start)

    def _fork_source(self) -> int | None:
        if not self._fork_source_loaded:
            self._fork_source_loaded = True
            if self._harness == Harness.CLAUDE_CODE.value and self._ctx.db is not None:
                with self._ctx.db.connect() as conn:
                    row = conn.execute(
                        "SELECT fork_source_agent_id FROM agents_meta WHERE id = %s",
                        (self._agent_id,),
                    ).fetchone()
                self._fork_source_id = row[0] if row and isinstance(row[0], int) else None
        return self._fork_source_id

    # meiva:note
    # A Claude Code fork writes its parent's copied rows into its new `.jsonl` on first start and
    # stamps copied `user` rows with the child's first `promptId`, so `_turn_start` lands inside
    # the inherited prefix while `_history_end` was 0 at `__init__`. Anchor `self._fork_floor` once
    # at the byte offset where the child's own rows begin (using child input wire IDs, else the
    # parent record's UUID boundary) and persist it per `(agent_id, harness, session_id)` so
    # later turns and post-interrupt rewinds never publish parent replies.
    def _ensure_fork_floor(self, file: RecordFile) -> bool:
        if self._fork_floor_loaded:
            return True
        sid = self._session_id()
        if sid is None:
            return False
        home = self._ctx.require_meiva_home()
        floor_path = fork_floor.fork_floor_path(home, self._agent_id, self._harness)
        stored = fork_floor.read_fork_floor(floor_path, session_id=sid)
        parent_id = self._fork_source()
        if stored is not None or parent_id is None:
            self._fork_floor = stored
            self._fork_floor_loaded = True
            return True
        cut = self._resolve_fork_cut(file, parent_id=parent_id, home=home)
        if cut is None:
            return False
        fork_floor.write_fork_floor(floor_path, session_id=sid, floor=cut)
        self._fork_floor = cut
        self._fork_floor_loaded = True
        return True

    def _resolve_fork_cut(self, file: RecordFile, *, parent_id: int, home: Path) -> int | None:
        keys = self._input_keys or self._child_db_input_keys()
        if keys:
            primary = wire_id(self._harness, self._input_keys[0]) if self._input_keys else None
            target_uuids = {wire_id(self._harness, key) for key in keys}
            matched = fork_floor.find_earliest_input_offset(file, target_uuids, primary)
            if matched is not None:
                return matched
        parent_uuids = self._parent_record_uuids(parent_id, home=home)
        if parent_uuids:
            parent_end, saw_child = fork_floor.parent_fork_cut(file, parent_uuids)
            if parent_end is not None:
                return parent_end if saw_child else None
        if self._history_end:
            return self._history_end
        return None

    def _child_db_input_keys(self) -> list[str]:
        if self._ctx.db is None:
            return []
        with self._ctx.db.connect() as conn:
            rows = query_all(
                conn,
                _InboundKeyRow,
                "SELECT id, kind, payload FROM inbound_messages "
                "WHERE agent_id = %s "
                "AND (kind = %s OR (kind = ANY(%s) AND claimed_at IS NOT NULL)) "
                "ORDER BY created_at ASC, id ASC LIMIT 20",
                (self._agent_id, InboundKind.FORK.value, list(DELIVERABLE_KINDS)),
            )
        keys: list[str] = []
        for row in rows:
            if row.kind == InboundKind.FORK.value:
                keys.append(f"control-{row.id}")
            else:
                keys.append(
                    recorded_input_key(row.id, row.payload if is_object_dict(row.payload) else None)
                )
        return keys

    def _parent_record_uuids(self, parent_id: int, *, home: Path) -> frozenset[str] | None:
        if self._parent_uuids_loaded:
            return self._parent_uuids
        self._parent_uuids_loaded = True
        registry = FileSessionRegistry(harness_sessions_dir(home=home))
        origin = registry.load(parent_id, harness=self._harness)
        if origin is None:
            return None
        parent_path = session_file(
            self._harness, self._ctx.require_environ(), Path(origin.cwd), origin.session_id
        )
        if parent_path is None:
            return None
        self._parent_uuids = frozenset(fork_floor.read_row_uuids(parent_path))
        return self._parent_uuids

    async def keys_with_recorded_output(self, keys: Sequence[str]) -> frozenset[str]:
        if not keys:
            return frozenset()
        sid = self._session_id()
        if sid is None:
            return frozenset()
        environ = self._ctx.require_environ()
        workspace = workspace_dir(self._agent_id, home=self._ctx.require_meiva_home())

        def _scan() -> frozenset[str]:
            path = self._find_session_file(self._harness, environ, workspace, sid)
            if path is None:
                return frozenset()
            return recorded_output_keys_in_file(
                self._harness, record_file(self._harness, path), keys
            )

        try:
            return await asyncio.to_thread(_scan)
        except Exception:
            logger.opt(exception=True).warning(
                "could not inspect persisted harness transcript before requeuing halted-turn inputs",
                agent_id=self._agent_id,
                harness=self._harness,
                session_id=sid,
                keys=list(keys),
            )
            return frozenset()


def recorded_output_keys_in_file(
    harness: str,
    file: RecordFile,
    keys: Sequence[str],
    *,
    max_scan_bytes: int = RECORD_OUTPUT_SCAN_BYTES,
) -> frozenset[str]:
    unread = UnreadRows()
    return scan_output_keys(
        file,
        {wire_id(harness, key): key for key in keys},
        lambda rows: entry_reader(harness, unread).entries(rows),
        max_scan_bytes=max_scan_bytes,
    )
