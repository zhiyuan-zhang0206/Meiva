# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from dataclasses import dataclass

from psycopg import AsyncConnection

from base.db.rows import aquery_all
from services.agent_runner.agent_host.scheduling.record_recovery.model import LEDGER, PreparedSource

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
