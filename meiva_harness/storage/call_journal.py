"""Every finished model call of one agent's sessions, written before the Host hears of it.

It has its own file: a call must be on disk before the turn's next checkpoint, and must outlive a turn
that never reaches a final one. Each row names the input its turn was opened with, so the Host finds
the calls of a turn it saw no end of when it reads the records of that input.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from base.api_contracts.harness.arp.jsonl import CallUsage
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
        """Store `call` under the input being worked on; between turns, under the last one."""
        with CALL_JOURNAL_DB.write(self.database, darwin=self.darwin, timeout_s=_TIMEOUT_S) as conn:
            _ = conn.execute(
                "INSERT INTO model_calls (call_id, input_key, call) VALUES (?, coalesce(?, "
                "(SELECT input_key FROM model_calls ORDER BY rowid DESC LIMIT 1)), ?)",
                (call.call_id, input_key, call.model_dump_json()),
            )


def journaled_calls(database: Path, input_keys: Sequence[str]) -> tuple[CallUsage, ...]:
    """The calls made while `input_keys` were worked on, in the order they finished."""
    with CALL_JOURNAL_DB.read_if_installed(database, timeout_s=_TIMEOUT_S) as conn:
        if conn is None:
            return ()
        rows = object_sequence(
            conn.execute(
                "SELECT call FROM model_calls "
                "WHERE input_key IN (SELECT value FROM json_each(?)) ORDER BY rowid",
                (json.dumps(tuple(input_keys)),),
            ).fetchall()
        )
    return tuple(CallUsage.model_validate_json(_call_text(row)) for row in rows)


def _call_text(row: object) -> str:
    match row:
        case (str() as text,):
            return text
        case _:
            raise ValueError("Malformed model call row")
