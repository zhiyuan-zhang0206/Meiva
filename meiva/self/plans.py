from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import LiteralString

__all__ = [
    "SqlStatement",
    "compact_statement",
    "restart_statements",
    "terminate_statement",
]

_UPDATE_OVERLAY = (
    "UPDATE agents_meta "
    "SET config_overlay = COALESCE(config_overlay, '{}'::jsonb) || %s::jsonb "
    "WHERE id = %s"
)
_INSERT_RESTART = (
    "INSERT INTO inbound_messages (agent_id, content, kind, source, payload) "
    "VALUES (%s, %s, 'restart', 'self', %s::jsonb)"
)
_INSERT_TERMINATE = (
    "INSERT INTO inbound_messages (agent_id, content, kind, source) "
    "VALUES (%s, %s, 'terminate', 'self')"
)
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


# meiva:note
# The rows a self-restart writes, in order: the overlay merge when one was given, then the
# restart inbound carrying it. The overlay arrives already validated and normalised by the
# shell, which checks the final stored pair under the row lock before running these.
# meiva:link meiva/self/README.md
def restart_statements(
    agent_id: int, message: str, config_overlay: Mapping[str, object] | None
) -> tuple[SqlStatement, ...]:
    if not config_overlay:
        return (SqlStatement(_INSERT_RESTART, (agent_id, message, None)),)
    overlay = dict(config_overlay)
    return (
        SqlStatement(_UPDATE_OVERLAY, (json.dumps(overlay), agent_id)),
        SqlStatement(
            _INSERT_RESTART,
            (agent_id, message, json.dumps({"config_overlay": overlay}, sort_keys=True)),
        ),
    )


def terminate_statement(target_id: int, message: str | None = None) -> SqlStatement:
    return SqlStatement(_INSERT_TERMINATE, (target_id, message.strip() if message else ""))


def compact_statement(agent_id: int, summary: str) -> SqlStatement:
    return SqlStatement(_INSERT_COMPACT, (agent_id, summary))
