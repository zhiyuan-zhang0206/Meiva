from __future__ import annotations

from dataclasses import dataclass
from typing import LiteralString

__all__ = [
    "SqlStatement",
    "compact_statement",
]

_INSERT_COMPACT = (
    "INSERT INTO inbound_messages (agent_id, content, kind) VALUES (%s, %s, 'compact_summary')"
)


# meiva:note
# One statement the `meiva.self` shell runs on its cursor. The lifecycle entries decide what
# to write here, as values; the shell owns the transaction, the cursor and the wake.
# meiva:link meiva/self/README.md
@dataclass(frozen=True, slots=True)
class SqlStatement:
    sql: LiteralString
    params: tuple[object, ...]


def compact_statement(agent_id: int, summary: str) -> SqlStatement:
    return SqlStatement(_INSERT_COMPACT, (agent_id, summary))
