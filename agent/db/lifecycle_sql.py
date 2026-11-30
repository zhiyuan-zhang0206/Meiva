from typing import LiteralString

from base.agents.incarnation.lifecycle_commands import after_external_terminate

LIFECYCLE_COMMAND_HEAD: LiteralString = (
    "SELECT id FROM inbound_messages m WHERE agent_id=%s "  # noqa: S608
    "AND kind IN ('restart','terminate') AND status IN ('pending','claimed') "
    f"AND (status='claimed' OR {after_external_terminate('m')}) "
    "ORDER BY id LIMIT 1"
)
