# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Iterator
from hashlib import sha256

from psycopg import AsyncConnection

from base.agents.history.transcript_timeline.record.harness import input_wire_ids
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.session.transcript.record_file import FileRow
from services.agent_runner.agent_host.scheduling.record_recovery.model import PreparedSource


async def stage_usage_witnesses(conn: AsyncConnection, source: PreparedSource) -> None:
    witnesses: dict[str, tuple[int, str]] = {}
    for key, offset, digest in _witnesses(source):
        _ = witnesses.setdefault(key, (offset, digest))
    if not witnesses:
        return
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id,source_kind,fact_key,content_digest,source_offset)
        SELECT %s,'record',fact_key,content_digest,source_offset
        FROM unnest(%s::text[],%s::bigint[],%s::text[])
            AS witness(fact_key,source_offset,content_digest)
        ON CONFLICT (binding_id,source_kind,fact_key) DO NOTHING
        """,
        (
            source.binding.binding_id,
            list(witnesses),
            [offset for offset, _digest in witnesses.values()],
            [digest for _offset, digest in witnesses.values()],
        ),
    )


def _witnesses(source: PreparedSource) -> Iterator[tuple[str, int, str]]:
    harness = source.binding.harness
    keys = dict(source.timeline_input_keys)
    for candidate in source.batch.candidates:
        offset, end = candidate.main_offset, candidate.record_end
        if offset is None or end is None or offset < source.watermark.legacy_settled_cut:
            continue
        if end > source.batch.cut.position:
            continue
        raw = candidate.data
        row = FileRow(offset, end, {**raw, ROW_KEY: keys[offset]} if offset in keys else raw)
        for selector in _selectors(harness, row):
            key = "usage:" + sha256(selector.encode()).hexdigest()
            yield key, offset, candidate.content_digest


def _selectors(harness: str, row: FileRow) -> Iterator[str]:
    raw = row.row
    if harness == "codex":
        payload = raw.get("payload")
        if not is_object_dict(payload) or not isinstance(turn := payload.get("turn_id"), str):
            return
        if raw.get("type") == "token_usage_record" or (
            raw.get("type") == "event_msg"
            and payload.get("type")
            in ("task_started", "item_completed", "task_complete", "turn_aborted")
        ):
            yield f"turn:{turn}"
        return
    if harness == "antigravity" and raw.get("type") == "SYSTEM_MESSAGE":
        yield f"position:{row.offset}"
    if raw.get("isSidechain") is not True:
        for key in input_wire_ids(harness, (row,)):
            yield f"input:{key}"
