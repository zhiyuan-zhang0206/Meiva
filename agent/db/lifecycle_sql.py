from typing import LiteralString

LIFECYCLE_COMMAND_HEAD: LiteralString = (
    "SELECT id FROM inbound_messages WHERE agent_id=%s "
    "AND kind IN ('restart','terminate') AND status IN ('pending','claimed') "
    "ORDER BY id LIMIT 1"
)
