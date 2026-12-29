"""A system notice that is shown at once and waits for the Agent's next turn without one.

The notice is marked in the inbox row's existing `payload_json` with `"opens_turn": false`. A
reader that predates the mark ignores the unknown key and treats the notice as ordinary input
(it may open a turn), and no stored enum value changes. Its timeline item is completed from the
start: it waits for no turn.
"""

from __future__ import annotations

import json

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

QUIET_NOTICE_PAYLOAD = '{"opens_turn":false}'
"""The `payload_json` of a system notice that opens no turn of its own."""


def is_quiet_notice(kind: InboxKind, payload_json: str | None) -> bool:
    """Whether this stored inbox row is a notice that opens no turn when it is alone."""
    if kind is not InboxKind.SYSTEM_NOTICE or not payload_json:
        return False
    payload = object_of(json.loads, payload_json)
    return is_object_dict(payload) and payload.get("opens_turn") is False


def opens_turn_sql(table: str = "host_inbox") -> str:
    """The SQL condition over the inbox table that is true for a row that opens a turn.

    The SQL form of `is_quiet_notice`: every row opens a turn except a stored system notice whose
    payload marks `"opens_turn": false`. `COALESCE` keeps a row without a payload a row that
    opens a turn."""
    return (
        f"NOT ({table}.kind = '{InboxKind.SYSTEM_NOTICE.value}' AND COALESCE("
        f"json_type({table}.payload_json, '$.opens_turn'), '') = 'false')"
    )
