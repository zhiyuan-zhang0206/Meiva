from __future__ import annotations

import difflib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from base.host.env.boot_actions import enter_scratch_home  # noqa: E402

if __name__ == "__main__":
    enter_scratch_home()

from base.agents.runtime_events.timing import TurnTiming  # noqa: E402
from base.api_contracts.runtime_event import (  # noqa: E402
    ActiveDraftBlock,
    RuntimeBodyState,
    RuntimeEventBody,
    RuntimeEventKind,
    RuntimeEventV2,
    RuntimeInputBody,
    RuntimeProvenance,
    RuntimeReasoningBody,
    RuntimeReplyBody,
    RuntimeToolCallBody,
    RuntimeToolResultBody,
    format_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode  # noqa: E402
from base.events.live.projection import AgentUpdated, TimelineDraft, TimelineHead  # noqa: E402
from gateway.agents.history.runtime_timeline import TimelinePage  # noqa: E402
from services.agent_runner.agent_host.timeline.live_tracker import LiveBlockTracker  # noqa: E402

DEFAULT_OUTPUT = (
    _REPO_ROOT / "tests" / "fixtures" / "runtime_timeline" / "i3_working_clock_scenario.json"
)
_AGENT_ID = 101
_EPOCH = 0
_CONTEXT_ID = "ctx-i3-scenario"
_TURN_ID = "turn-i3-scenario"
_T0 = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)


def _ts(offset_s: int) -> datetime:
    return _T0 + timedelta(seconds=offset_s)


def _fixture_source_key(seq: int) -> str:
    prefix = f"i3-scenario-seq-{seq:02d}-"
    return prefix + ("A" * (43 - len(prefix)))


def _settled_event(
    seq: int,
    kind: RuntimeEventKind,
    *,
    block_id: str | None,
    started_at: datetime,
    ended_at: datetime,
    body: RuntimeEventBody,
    provenance: RuntimeProvenance = RuntimeProvenance.NATIVE,
) -> RuntimeEventV2:
    return RuntimeEventV2(
        schema_version=2,
        agent_id=_AGENT_ID,
        seq=str(seq),
        epoch=_EPOCH,
        context_id=_CONTEXT_ID,
        kind=kind,
        source_key=_fixture_source_key(seq),
        turn_id=_TURN_ID,
        block_id=block_id,
        provenance=provenance,
        started_at=format_utc_ms(started_at),
        ended_at=format_utc_ms(ended_at),
        body_state=RuntimeBodyState.AVAILABLE,
        body=body,
    )


def _page_snapshot(
    *,
    server_now: datetime,
    head_seq: int,
    active_turn_id: str | None,
    active_turn_started_at: datetime | None,
    items: list[RuntimeEventV2],
    active_drafts: list[ActiveDraftBlock],
) -> dict[str, object]:
    fence: list[str | None] = [
        item.block_id
        for item in items
        if item.block_id is not None
        and item.kind
        in (
            RuntimeEventKind.REPLY,
            RuntimeEventKind.REASONING,
            RuntimeEventKind.TOOL_CALL,
            RuntimeEventKind.TOOL_RESULT,
        )
    ]
    page = TimelinePage(
        server_now=format_utc_ms(server_now),
        head_seq=str(head_seq),
        retention_floor="0",
        scanned_through=str(head_seq),
        active_epoch=_EPOCH,
        active_context_id=_CONTEXT_ID,
        active_turn_id=active_turn_id,
        active_turn_started_at=(
            None if active_turn_started_at is None else format_utc_ms(active_turn_started_at)
        ),
        older_before_seq=None,
        fence=fence,
        fence_after_seq=None,
        reset_window=False,
        quote_eligible=[
            str(item.seq)
            for item in items
            if item.kind in (RuntimeEventKind.INPUT, RuntimeEventKind.REPLY)
        ],
        items=items,
        active_drafts=active_drafts,
        delivery_mode=UserDeliveryMode.PREFIX,
    )
    return page.model_dump(mode="json")


def _persisted_events() -> list[RuntimeEventV2]:
    timing = TurnTiming(_T0)
    in1_s, in1_e = timing.complete("input", _ts(0))
    r1_s, r1_e = timing.complete("reasoning", _ts(4))
    tc1_s, tc1_e = timing.complete("tool_call", _ts(5), call_key="blk-tool-1")
    tr1_s, tr1_e = timing.complete("tool_result", _ts(8), call_key="blk-tool-1")
    rep1_s, rep1_e = timing.complete("reply", _ts(10))
    r2_s, r2_e = timing.complete("reasoning", _ts(13))
    in2_s, in2_e = timing.complete("input", _ts(14))
    rep2_s, rep2_e = timing.complete("reply", _ts(18))
    return [
        _settled_event(
            2,
            RuntimeEventKind.INPUT,
            block_id="blk-input-1",
            started_at=in1_s,
            ended_at=in1_e,
            provenance=RuntimeProvenance.INBOUND,
            body=RuntimeInputBody(
                text="Inspect cluster status and report progress",
                created_at=format_utc_ms(in1_e),
                source="user",
                inbound_id=1001,
            ),
        ),
        _settled_event(
            3,
            RuntimeEventKind.REASONING,
            block_id="blk-reason-1",
            started_at=r1_s,
            ended_at=r1_e,
            body=RuntimeReasoningBody(
                text="Checking service health first.",
                created_at=format_utc_ms(r1_e),
            ),
        ),
        _settled_event(
            4,
            RuntimeEventKind.TOOL_CALL,
            block_id="blk-tool-1",
            started_at=tc1_s,
            ended_at=tc1_e,
            body=RuntimeToolCallBody(
                text="meiva status --json",
                created_at=format_utc_ms(tc1_e),
                source="bash",
            ),
        ),
        _settled_event(
            5,
            RuntimeEventKind.TOOL_RESULT,
            block_id="blk-tool-1",
            started_at=tr1_s,
            ended_at=tr1_e,
            body=RuntimeToolResultBody(
                text="all 5 runners healthy",
                created_at=format_utc_ms(tr1_e),
            ),
        ),
        _settled_event(
            6,
            RuntimeEventKind.REPLY,
            block_id="blk-reply-1",
            started_at=rep1_s,
            ended_at=rep1_e,
            body=RuntimeReplyBody(
                text="Initial health check passed; running verification next.",
                created_at=format_utc_ms(rep1_e),
                user_facing=True,
                publication_key="assistant:msg-1:0.0",
            ),
        ),
        _settled_event(
            7,
            RuntimeEventKind.REASONING,
            block_id="blk-reason-2",
            started_at=r2_s,
            ended_at=r2_e,
            body=RuntimeReasoningBody(
                text="Continuing verification after visible reply.",
                created_at=format_utc_ms(r2_e),
            ),
        ),
        _settled_event(
            8,
            RuntimeEventKind.INPUT,
            block_id="blk-input-2",
            started_at=in2_s,
            ended_at=in2_e,
            provenance=RuntimeProvenance.INBOUND,
            body=RuntimeInputBody(
                text="Also include disk usage summary",
                created_at=format_utc_ms(in2_e),
                source="user",
                inbound_id=1002,
            ),
        ),
        _settled_event(
            9,
            RuntimeEventKind.REPLY,
            block_id="blk-reply-2",
            started_at=rep2_s,
            ended_at=rep2_e,
            body=RuntimeReplyBody(
                text="Verification complete and disk usage is nominal.",
                created_at=format_utc_ms(rep2_e),
                user_facing=True,
                publication_key="assistant:msg-2:0.0",
            ),
        ),
    ]


def build_i3_working_clock_scenario() -> dict[str, object]:
    persisted = _persisted_events()
    tracker = LiveBlockTracker(
        agent_id=_AGENT_ID,
        epoch=_EPOCH,
        context_id=_CONTEXT_ID,
        turn_id=_TURN_ID,
        turn_started_at=_T0,
    )
    raw_frames: list[str] = []
    pages: dict[str, dict[str, object]] = {}

    pages["other_agent"] = _page_snapshot(
        server_now=_ts(1),
        head_seq=0,
        active_turn_id=None,
        active_turn_started_at=None,
        items=[],
        active_drafts=[],
    )
    pages["initial_empty_block"] = _page_snapshot(
        server_now=_ts(1),
        head_seq=2,
        active_turn_id=_TURN_ID,
        active_turn_started_at=_T0,
        items=persisted[:1],
        active_drafts=[],
    )

    tracker.activate_streaming("blk-reason-1", "reasoning", now=_ts(1), enqueue=raw_frames.append)
    _ = tracker.emit(
        "blk-reason-1",
        "reasoning",
        "Checking service ",
        replace=False,
        now=_ts(2),
        enqueue=raw_frames.append,
    )
    pages["mid_reasoning"] = _page_snapshot(
        server_now=_ts(3),
        head_seq=2,
        active_turn_id=_TURN_ID,
        active_turn_started_at=_T0,
        items=persisted[:1],
        active_drafts=list(tracker.snapshot().blocks),
    )

    _ = tracker.emit(
        "blk-reason-1",
        "reasoning",
        "health ",
        replace=False,
        now=_ts(3),
        enqueue=raw_frames.append,
    )
    _ = tracker.emit(
        "blk-reason-1",
        "reasoning",
        "first.",
        replace=False,
        done=True,
        now=_ts(4),
        enqueue=raw_frames.append,
    )
    _ = tracker.emit(
        "blk-tool-1",
        "tool_call",
        "meiva status --json",
        replace=True,
        done=True,
        now=_ts(5),
        enqueue=raw_frames.append,
        call_key="blk-tool-1",
        source="bash",
    )
    _ = tracker.emit(
        "blk-tool-1",
        "tool_result",
        "",
        replace=False,
        done=False,
        now=_ts(5),
        enqueue=raw_frames.append,
        call_key="blk-tool-1",
    )
    _ = tracker.emit(
        "blk-tool-1",
        "tool_result",
        "all 5 runners healthy",
        replace=True,
        done=True,
        now=_ts(8),
        enqueue=raw_frames.append,
        call_key="blk-tool-1",
    )
    pages["after_tool_result"] = _page_snapshot(
        server_now=_ts(8),
        head_seq=2,
        active_turn_id=_TURN_ID,
        active_turn_started_at=_T0,
        items=persisted[:1],
        active_drafts=list(tracker.snapshot().blocks),
    )

    tracker.activate_streaming("blk-reply-1", "reply", now=_ts(9), enqueue=raw_frames.append)
    _ = tracker.emit(
        "blk-reply-1",
        "reply",
        "Initial health check passed; ",
        replace=False,
        now=_ts(9),
        enqueue=raw_frames.append,
    )
    _ = tracker.emit(
        "blk-reply-1",
        "reply",
        "running verification next.",
        replace=False,
        done=True,
        now=_ts(10),
        enqueue=raw_frames.append,
    )
    delivered_reply_index = len(raw_frames)
    pages["after_visible_reply_empty_next_block"] = _page_snapshot(
        server_now=_ts(11),
        head_seq=6,
        active_turn_id=_TURN_ID,
        active_turn_started_at=_T0,
        items=persisted[:5],
        active_drafts=[],
    )

    tracker.activate_streaming("blk-reason-2", "reasoning", now=_ts(11), enqueue=raw_frames.append)
    _ = tracker.emit(
        "blk-reason-2",
        "reasoning",
        "Continuing verification ",
        replace=False,
        now=_ts(12),
        enqueue=raw_frames.append,
    )
    pages["continuing_after_visible_reply"] = _page_snapshot(
        server_now=_ts(12),
        head_seq=6,
        active_turn_id=_TURN_ID,
        active_turn_started_at=_T0,
        items=persisted[:5],
        active_drafts=[
            block for block in tracker.snapshot().blocks if block.block_id == "blk-reason-2"
        ],
    )
    _ = tracker.emit(
        "blk-reason-2",
        "reasoning",
        "after visible reply.",
        replace=False,
        done=True,
        now=_ts(13),
        enqueue=raw_frames.append,
    )

    _ = tracker.emit(
        "blk-input-2",
        "input",
        "Also include disk usage summary",
        replace=True,
        done=True,
        now=_ts(14),
        enqueue=raw_frames.append,
        source="user",
        inbound_id=1002,
    )
    tracker.activate_streaming("blk-reply-2", "reply", now=_ts(15), enqueue=raw_frames.append)
    _ = tracker.emit(
        "blk-reply-2",
        "reply",
        "Verification complete ",
        replace=False,
        now=_ts(15),
        enqueue=raw_frames.append,
    )
    pages["mid_turn_steered_input"] = _page_snapshot(
        server_now=_ts(16),
        head_seq=6,
        active_turn_id=_TURN_ID,
        active_turn_started_at=_T0,
        items=persisted[:5],
        active_drafts=[
            block
            for block in tracker.snapshot().blocks
            if block.block_id in {"blk-reason-2", "blk-input-2", "blk-reply-2"}
        ],
    )
    _ = tracker.emit(
        "blk-reply-2",
        "reply",
        "and disk usage is nominal.",
        replace=False,
        done=True,
        now=_ts(18),
        enqueue=raw_frames.append,
    )
    _ = tracker.close_all(now=_ts(18), enqueue=raw_frames.append)

    sse_frames: list[dict[str, object]] = [
        TimelineDraft.model_validate_json(raw).model_dump(mode="json") for raw in raw_frames
    ]
    sse_frames.insert(
        delivered_reply_index,
        TimelineHead(agent_id=_AGENT_ID, head_seq="6", freshness="fresh").model_dump(mode="json"),
    )
    sse_frames.append(
        TimelineHead(agent_id=_AGENT_ID, head_seq="10", freshness="fresh").model_dump(mode="json")
    )
    pages["turn_ended_settled"] = _page_snapshot(
        server_now=_ts(19),
        head_seq=10,
        active_turn_id=None,
        active_turn_started_at=None,
        items=persisted,
        active_drafts=[],
    )
    return {
        "schema_version": 1,
        "agent_id": _AGENT_ID,
        "epoch": _EPOCH,
        "context_id": _CONTEXT_ID,
        "turn_id": _TURN_ID,
        "turn_started_at": format_utc_ms(_T0),
        "turn_ended_at": format_utc_ms(_ts(18)),
        "agent_updated": AgentUpdated(agent_id=_AGENT_ID).model_dump(mode="json"),
        "pages": pages,
        "sse_frames": sse_frames,
    }


def render_fixture() -> str:
    return json.dumps(build_i3_working_clock_scenario(), indent=2, ensure_ascii=True) + "\n"


def main(argv: list[str]) -> int:
    check_mode = "--check" in argv
    positional = [arg for arg in argv if arg != "--check"]
    target = Path(positional[0]) if positional else DEFAULT_OUTPUT
    expected = render_fixture()
    if check_mode:
        actual = target.read_text(encoding="utf-8") if target.exists() else ""
        if actual != expected:
            diff = "".join(
                difflib.unified_diff(
                    actual.splitlines(keepends=True),
                    expected.splitlines(keepends=True),
                    fromfile=str(target),
                    tofile="expected",
                )
            )
            sys.stderr.write(
                f"ERROR: {target} is out of sync with runtime timeline backend code.\n"
                "Run `.venv/bin/python scripts/codegen/dump_runtime_timeline_fixtures.py` to regenerate.\n"
                f"{diff[:2000]}\n"
            )
            return 1
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = target.write_text(expected, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
