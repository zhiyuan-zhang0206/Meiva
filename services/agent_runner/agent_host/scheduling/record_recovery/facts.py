# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from dataclasses import dataclass, replace

from psycopg import AsyncConnection

from base.db.rows import aquery_all
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import StaleSourceError
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    IDENTITY_PREFIX,
    SourceCandidate,
    record_bytes_key,
    record_fact_key,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    TIMING,
    PreparedSource,
    SourceWatermark,
)

type CandidateFacts = tuple[tuple[SourceCandidate, str], ...]

_INSERT_FACT = """
    INSERT INTO runtime_source_facts
        (binding_id,source_kind,fact_key,content_digest,source_offset)
    SELECT %s,%s,item.fact_key,item.content_digest,item.source_offset
    FROM unnest(%s::text[],%s::text[],%s::bigint[]) WITH ORDINALITY
      AS item(fact_key,content_digest,source_offset,input_order)
    ORDER BY item.input_order
    ON CONFLICT (binding_id,source_kind,fact_key) DO NOTHING
    RETURNING fact_key
"""
_UPSERT_TIMING = """
    INSERT INTO runtime_source_facts AS prior
        (binding_id,source_kind,fact_key,content_digest,source_offset)
    SELECT %s,%s,item.fact_key,item.content_digest,item.source_offset
    FROM unnest(%s::text[],%s::text[],%s::bigint[]) AS item(fact_key,content_digest,source_offset)
    ON CONFLICT (binding_id,source_kind,fact_key) DO UPDATE
    SET content_digest=EXCLUDED.content_digest
    WHERE prior.content_digest<>EXCLUDED.content_digest
    RETURNING fact_key
"""


def candidate_facts(prepared: PreparedSource) -> CandidateFacts:
    source = prepared.watermark
    settled = set(source.settled_keys)
    return tuple(
        (
            candidate,
            record_fact_key(prepared.binding.harness, candidate)
            if source.source_kind == RECORD
            else candidate.key,
        )
        for candidate in prepared.batch.candidates
        if candidate.key not in settled
    )


def projectable_rows(
    prepared: PreparedSource, fresh: tuple[SourceCandidate, ...]
) -> PreparedSource:
    if prepared.watermark.source_kind != RECORD:
        return prepared
    offsets = {row.main_offset for row in fresh}
    settled = set(prepared.watermark.settled_keys)
    candidates = tuple(
        row for row in prepared.batch.candidates if row.main_offset in offsets or row.key in settled
    )
    return replace(prepared, batch=replace(prepared.batch, candidates=candidates))


async def sample_projectable_rows(
    conn: AsyncConnection, prepared: PreparedSource, facts: CandidateFacts
) -> PreparedSource:
    if prepared.watermark.source_kind != RECORD or not facts:
        return prepared
    cursor = await conn.execute(
        "SELECT fact_key FROM runtime_source_facts "
        "WHERE binding_id=%s AND source_kind='record' AND fact_key=ANY(%s)",
        (prepared.binding.binding_id, [key for _, key in facts]),
    )
    seen = {row[0] for row in await cursor.fetchall()}
    if prepared.batch.repair is not None:
        seen.update(key for key, _digest, _offset in prepared.batch.repair.recovered_facts)
    fresh: list[SourceCandidate] = []
    for candidate, key in facts:
        if key not in seen:
            seen.add(key)
            fresh.append(candidate)
    return projectable_rows(prepared, tuple(fresh))


async def stage_facts(
    conn: AsyncConnection, source: SourceWatermark, facts: CandidateFacts
) -> tuple[SourceCandidate, ...]:
    if not facts:
        return ()
    if source.source_kind == TIMING:
        return await _stage_timing_facts(conn, source, facts)
    result = await conn.execute(
        _INSERT_FACT,
        (
            source.binding_id,
            source.source_kind,
            [key for _, key in facts],
            [candidate.content_digest for candidate, _ in facts],
            [candidate.main_offset for candidate, _ in facts],
        ),
    )
    inserted = {row[0] for row in await result.fetchall()}
    fresh: list[SourceCandidate] = []
    conflicts: list[tuple[SourceCandidate, str]] = []
    for candidate, key in facts:
        if key in inserted:
            inserted.remove(key)
            fresh.append(candidate)
        else:
            conflicts.append((candidate, key))
    duplicates: dict[str, SourceCandidate] = {}
    check: list[tuple[SourceCandidate, str]] = []
    for candidate, key in conflicts:
        if source.source_kind == RECORD and key.startswith(IDENTITY_PREFIX):
            _ = duplicates.setdefault(record_bytes_key(candidate), candidate)
        else:
            check.append((candidate, key))
    if check:
        await _verify_conflicts(conn, source, check)
    if duplicates:
        await _stage_duplicate_rows(conn, source, duplicates)
    return tuple(fresh)


async def _stage_timing_facts(
    conn: AsyncConnection, source: SourceWatermark, facts: CandidateFacts
) -> tuple[SourceCandidate, ...]:
    result = await conn.execute(
        _UPSERT_TIMING,
        (
            source.binding_id,
            source.source_kind,
            [key for _, key in facts],
            [candidate.content_digest for candidate, _ in facts],
            [candidate.main_offset for candidate, _ in facts],
        ),
    )
    changed = {row[0] for row in await result.fetchall()}
    return tuple(candidate for candidate, key in facts if key in changed)


@dataclass(frozen=True, slots=True)
class _StoredFact:
    fact_key: str
    content_digest: str
    source_offset: int | None


async def _verify_conflicts(
    conn: AsyncConnection, source: SourceWatermark, facts: list[tuple[SourceCandidate, str]]
) -> None:
    stored = {
        fact.fact_key: (fact.content_digest, fact.source_offset)
        for fact in await aquery_all(
            conn,
            _StoredFact,
            """
            SELECT fact_key,content_digest,source_offset FROM runtime_source_facts
            WHERE binding_id=%s AND source_kind=%s AND fact_key=ANY(%s)
            """,
            (source.binding_id, source.source_kind, list({key for _, key in facts})),
        )
    }
    if any(stored.get(key) != (item.content_digest, item.main_offset) for item, key in facts):
        raise StaleSourceError("source fact key now refers to different evidence")


async def _stage_duplicate_rows(
    conn: AsyncConnection, source: SourceWatermark, duplicates: dict[str, SourceCandidate]
) -> None:
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id,source_kind,fact_key,content_digest,source_offset)
        SELECT %s,'record',fact_key,content_digest,source_offset
        FROM unnest(%s::text[],%s::text[],%s::bigint[]) AS item(fact_key,content_digest,source_offset)
        ON CONFLICT (binding_id,source_kind,fact_key)
        DO UPDATE SET retired_record_witness=false
        WHERE runtime_source_facts.retired_record_witness
        """,
        (
            source.binding_id,
            list(duplicates),
            [item.content_digest for item in duplicates.values()],
            [item.main_offset for item in duplicates.values()],
        ),
    )


_TERMINAL = "ledger-terminal:"


@dataclass(frozen=True, slots=True)
class _FactKey:
    fact_key: str


def _sent_locator(ref: str) -> tuple[str, str] | None:
    fields = ref.split(":", 3)
    if len(fields) != 4 or fields[0] != "ledger" or not fields[3].startswith("sent:"):
        return None
    return fields[3].removeprefix("sent:"), fields[2]


async def reconcile_ledger(conn: AsyncConnection, prepared: PreparedSource) -> tuple[str, ...]:
    if prepared.watermark.source_kind != LEDGER:
        return ()
    retained: dict[tuple[str, str], str] = {}
    for ref in prepared.watermark.pending_refs:
        parsed = _sent_locator(ref)
        if parsed is not None:
            _ = retained.setdefault(parsed, ref)
    await _observe_ledger(conn, prepared, retained)
    if not retained:
        return ()
    keys = {key for key, _digest in retained}
    proofs = await aquery_all(
        conn,
        _FactKey,
        """
        SELECT fact_key FROM runtime_source_facts
        WHERE binding_id=%s AND source_kind='input_ledger' AND fact_key=ANY(%s)
        """,
        (prepared.binding.binding_id, [f"{_TERMINAL}{key}" for key in keys]),
    )
    terminal = {proof.fact_key.removeprefix(_TERMINAL) for proof in proofs}
    for settled in prepared.watermark.settled_keys:
        event, _, key = settled.partition(":")
        if event in ("bound", "dropped"):
            terminal.add(key)
    return tuple(ref for (key, _digest), ref in retained.items() if key not in terminal)


async def _observe_ledger(
    conn: AsyncConnection, prepared: PreparedSource, retained: dict[tuple[str, str], str]
) -> None:
    terminal: dict[str, tuple[str, int]] = {}
    for item in prepared.ledger_entries:
        event, separator, key = item.key.partition(":")
        if separator != ":" or item.source_offset is None:
            raise ValueError("a ledger entry needs its original event and byte offset")
        if event == "sent":
            _ = retained.setdefault(
                (key, item.content_digest),
                f"ledger:{item.source_offset}:{item.content_digest}:{item.key}",
            )
        elif event in ("bound", "dropped"):
            _ = terminal.setdefault(f"{_TERMINAL}{key}", (item.content_digest, item.source_offset))
        else:
            raise ValueError("unknown input ledger event")
    if not terminal:
        return
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id,source_kind,fact_key,content_digest,source_offset)
        SELECT %s,'input_ledger',fact_key,content_digest,source_offset
        FROM unnest(%s::text[],%s::text[],%s::bigint[])
            AS proof(fact_key,content_digest,source_offset)
        ON CONFLICT (binding_id,source_kind,fact_key) DO NOTHING
        """,
        (
            prepared.binding.binding_id,
            list(terminal),
            [digest for digest, _offset in terminal.values()],
            [offset for _digest, offset in terminal.values()],
        ),
    )
