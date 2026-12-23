"""Find what is wrong in the ledgers' external CLI calls: missing, held twice, or without a price.

The Host booked these calls by completed turn until `BOOKED_PER_CALL_FROM`, so it missed interrupted
and failed turns, sub-agents and compactions. Its startup scan could once also take another
Agent's session for the Agent's own and book that session's calls again.
`deploy_tools/usage_backfill.py` runs this once per Host; delete both when every Host has.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from sqlite3 import Connection
from typing import Final, LiteralString
from uuid import UUID

from base.api_contracts.runtime_locators import RecordHarness
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.pricing import PriceBook
from meiva_meta_harness.agent_host.invocation.provider.recorded_calls import CallReader, RecordHome
from meiva_meta_harness.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    price_recorded_call,
    price_usage_row,
)

from .model_calls import call_key, unbooked_calls

# As a turn names it, and as a call id does.
_HARNESSES: Final[Mapping[str, RecordHarness]] = {
    "claude_code": "claude_code",
    "antigravity": "antigravity",
    "claude": "claude_code",
    "codex": "codex",
    "agy": "antigravity",
}

# The sessions the Host has a turn or a booked call of, whichever way it hosted them.
_SESSIONS_SQL: Final = """
SELECT DISTINCT json_extract(result_json, '$.harness'), json_extract(result_json, '$.session_id')
FROM host_projected_turns WHERE json_extract(result_json, '$.harness') <> 'meiva'
UNION
SELECT DISTINCT substr(call_id, 1, instr(call_id, ':') - 1),
    substr(call_id, instr(call_id, ':') + 1, 36)
FROM host_llm_usage_ledger
WHERE call_id GLOB 'claude:*' OR call_id GLOB 'codex:*' OR call_id GLOB 'agy:*'
"""

# The first day a Host ran external turns. The Postgres ledger it replaced counted earlier calls.
HOSTS_BOOK_FROM: Final = datetime(2026, 12, 14, tzinfo=UTC)

# An Agent can have moved to its Host later than that.
_START_SQL: Final = """
SELECT MIN(at) FROM (
    SELECT MIN(started_at) AS at FROM host_projected_turns
    UNION ALL SELECT MIN(occurred_at) FROM host_llm_usage_ledger
)
"""


def recorded_sessions(conn: Connection) -> tuple[tuple[RecordHarness, str], ...]:
    found: set[tuple[RecordHarness, str]] = set()
    for row in object_sequence(conn.execute(_SESSIONS_SQL).fetchall()):
        match row:
            case (str() as name, str() as session_id) if name in _HARNESSES:
                found.add((_HARNESSES[name], session_id))
            case _:
                raise ValueError("Malformed recorded session")
    return tuple(sorted(found))


def _is_cli_call(call_id: str) -> bool:
    """`<cli>:<session>:<call>`, read from a CLI's record. The Host's own calls have other ids."""
    parts = call_id.split(":", 2)
    return len(parts) == 3 and parts[0] in ("claude", "codex", "agy")


def _call_ids(conn: Connection) -> tuple[str, ...]:
    return _texts(conn, "SELECT call_id FROM host_llm_usage_ledger")


def booked_calls(conn: Connection) -> tuple[str, ...]:
    """The external CLI calls of the ledger."""
    return tuple(filter(_is_cli_call, _call_ids(conn)))


def skipped_rows(conn: Connection) -> Counter[str]:
    """How many ledger rows `booked_calls` leaves out, by what their ids start with."""
    others = (call_id for call_id in _call_ids(conn) if not _is_cli_call(call_id))
    return Counter(
        call_id.split(":", 1)[0] + ":" if ":" in call_id else "no prefix" for call_id in others
    )


def turn_sessions(conn: Connection) -> tuple[str, ...]:
    """The CLI sessions the Host has a turn of this Agent in: the ones that are its own."""
    return _texts(
        conn,
        "SELECT DISTINCT json_extract(result_json, '$.session_id') FROM host_projected_turns "
        "WHERE json_extract(result_json, '$.harness') <> 'meiva'",
    )


def _texts(conn: Connection, sql: LiteralString) -> tuple[str, ...]:
    values: list[str] = []
    for row in object_sequence(conn.execute(sql).fetchall()):
        match row:
            case (str() as value,):
                values.append(value)
            case _:
                raise ValueError("Malformed usage row")
    return tuple(values)


def session_of(call_id: str) -> str:
    return call_id.split(":", 2)[1]


def missing_usage(
    conn: Connection,
    agent: UUID,
    homes: Mapping[RecordHarness, RecordHome],
    *,
    session_owners: Mapping[str, UUID],
    owners: dict[str, tuple[UUID, str]],
    model: str | None,
    now: datetime,
    prices: PriceBook,
) -> Sequence[HostUsageRow]:
    """The rows to add, each at the time and the price of its call. Reads only.

    `owners` names who has each call (`call_key`) on this Host, and gains the ones found here: two
    Agents can know one session, and two sessions can hold one message.
    """
    match object_of(conn.execute(_START_SQL).fetchone):
        case (str() as raw,):
            start = max(HOSTS_BOOK_FROM, datetime.fromisoformat(raw))
        case _:
            return ()
    reader = CallReader()
    rows: list[HostUsageRow] = []
    for harness, session_id in recorded_sessions(conn):
        if session_owners.get(session_id, agent) != agent:
            continue
        home = homes[harness]
        calls = (
            call
            for call in reader.unread(home, session_id).calls
            if call.occurred_at is not None and call.occurred_at >= start
        )
        for call in unbooked_calls(conn, home, calls):
            owner = (agent, call.call_id)
            if owners.setdefault(call_key(call.call_id), owner) == owner:
                rows.append(price_recorded_call(call, fallback_model=model, now=now, prices=prices))
    return tuple(rows)


def unpriced_usage(conn: Connection, prices: PriceBook) -> Sequence[HostUsageRow]:
    """The rows booked without a price, each with the price of the time of its call, if there is one.
    Only the price is new; the billing mode here is not the row's."""
    rows: list[HostUsageRow] = []
    for row in object_sequence(
        conn.execute(
            "SELECT call_id, turn_inbox_id, occurred_at, model, calls, tokens_in, "
            "tokens_out, tokens_reasoning, cache_read, cache_write_5m, cache_write_1h, "
            "cache_write_30m FROM host_llm_usage_ledger WHERE cost_usd IS NULL"
        ).fetchall()
    ):
        match row:
            case (
                str() as call_id,
                int() as inbox_id,
                str() as occurred_at,
                str() as model,
                int() as calls,
                int() as tokens_in,
                int() as tokens_out,
                int() as tokens_reasoning,
                (int() | None) as cache_read,
                int() as write_5m,
                int() as write_1h,
                int() as write_30m,
            ):
                quoted = price_usage_row(
                    call_id=call_id,
                    turn_inbox_id=inbox_id,
                    occurred_at=datetime.fromisoformat(occurred_at),
                    source=None,
                    raw_model=model,
                    calls=calls,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    tokens_reasoning=tokens_reasoning,
                    cache_read=cache_read,
                    cache_write_5m=write_5m,
                    cache_write_1h=write_1h,
                    cache_write_30m=write_30m,
                    prices=prices,
                )
                rows.append(replace(quoted, model=model))
            case _:
                raise ValueError("Malformed usage ledger row")
    return tuple(rows)
