"""Every finished model call of one agent's sessions, written before the Host hears of it.

It has its own file: a call must be on disk before the turn's next checkpoint, and must outlive a turn
that never reaches a final one. The journal is append-only. Its rowid orders calls independently of their optional input attribution.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import DatabaseError

from base.api_contracts.harness.arp.jsonl import RECORD_BATCH_LIMIT, CallUsage
from base.host.boundary.untyped import object_sequence
from meiva_harness.storage.schema import CALL_JOURNAL_DB

CALL_JOURNAL_FILENAME = "model_calls.db"
_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class CallJournal:
    database: Path
    darwin: bool

    def ensure(self) -> None:
        CALL_JOURNAL_DB.ensure(self.database, darwin=self.darwin, timeout_s=_TIMEOUT_S)

    def record(self, call: CallUsage, input_key: str | None) -> None:
        """Store the call once, with its input key when it has one."""
        with CALL_JOURNAL_DB.write(self.database, darwin=self.darwin, timeout_s=_TIMEOUT_S) as conn:
            _ = conn.execute(
                "INSERT INTO model_calls (call_id, input_key, call) VALUES (?, ?, ?) "
                "ON CONFLICT(call_id) DO NOTHING",
                (call.call_id, input_key, call.model_dump_json()),
            )


@dataclass(frozen=True, slots=True)
class CallPage:
    calls: tuple[CallUsage, ...] = ()
    next_seq: int | None = None
    unreadable: str | None = None


def journaled_calls(database: Path, after_seq: int | None) -> CallPage:
    """Read one bounded page of the agent's append-only journal."""
    if after_seq is None:
        return CallPage()
    try:
        rows = _call_rows(database, after_seq)
    except (OSError, ValueError, DatabaseError) as error:
        return CallPage(unreadable=f"The journal cannot be read ({type(error).__name__})")
    calls: list[CallUsage] = []
    page = rows[:RECORD_BATCH_LIMIT]
    for _, text in page:
        try:
            calls.append(CallUsage.model_validate_json(text))
        except ValueError:
            continue
    damaged = len(page) - len(calls)
    next_seq = page[-1][0] if len(rows) > len(page) else None
    return CallPage(tuple(calls), next_seq, f"Damaged journal rows: {damaged}" if damaged else None)


def _call_rows(database: Path, after_seq: int) -> Sequence[tuple[int, str]]:
    with CALL_JOURNAL_DB.read_if_installed(database, timeout_s=_TIMEOUT_S) as conn:
        if conn is None:
            return ()
        rows = object_sequence(
            conn.execute(
                "SELECT rowid, call FROM model_calls WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (after_seq, RECORD_BATCH_LIMIT + 1),
            ).fetchall()
        )
    result: list[tuple[int, str]] = []
    for row in rows:
        match row:
            case (int() as seq, str() as text):
                result.append((seq, text))
            case _:
                raise ValueError("Malformed model call row")
    return result
