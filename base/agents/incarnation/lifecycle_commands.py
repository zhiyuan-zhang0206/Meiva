# meiva:note
# Payload markers and resurrection supersession of restart/terminate command rows.
#
# A restart/terminate command is an `inbound_messages` row that moves
# `pending -> claimed -> done`: the host claims it at the turn boundary and its
# apply (`agent.ownership.hosted.apply_hosted_lifecycle`) executes it and marks it
# done in one transaction. When its Native admission ends, the owner lock also closes matching
# foreground interrupts. Gateway takes that same lock to enqueue a stop.

from typing import LiteralString

# meiva:note
# System-family chats are notifications. Historical recovery markers do not
# exempt them or revive a terminated owner. SQL and Python share this predicate.
SYSTEM_NOTICE_SOURCE: LiteralString = "(m.source = 'system' OR starts_with(m.source, 'system:'))"


CLOSE_NATIVE_FOREGROUND_STOPS: LiteralString = (
    "UPDATE inbound_messages i SET status='done', "
    "payload=i.payload || jsonb_build_object('native_stop_result', %s::text) "
    "FROM agents_meta m WHERE m.id=%s AND i.agent_id=m.id AND m.harness='meiva' "
    "AND i.kind='interrupt' AND i.status IN ('pending','claimed') "
    "AND i.payload->>'native_stop_result' IS NULL "
    "AND COALESCE(i.payload->'native_stop_request',i.payload->'native_stop_target')"
    "->>'lease_id'=to_jsonb(m)->>'write_lease_id' "
    "AND COALESCE(i.payload->'native_stop_request',i.payload->'native_stop_target')"
    "->>'generation'=m.runtime_generation::text "
    "AND (COALESCE(i.payload->'native_stop_request',i.payload->'native_stop_target')"
    "->>'admission_at')::timestamptz=m.last_admission_at"
)


# meiva:link agent/docs/agent-runtime/host-policy.md
CONSUME_LEGACY_NATIVE_CLAIMS: LiteralString = (
    "UPDATE inbound_messages i SET status='done', "
    "payload=CASE WHEN %s THEN COALESCE(i.payload, '{}'::jsonb) "
    "|| jsonb_build_object('consumed_without_execution', true) ELSE i.payload END "
    "FROM agents_meta m WHERE m.id=%s AND i.agent_id=m.id AND m.harness='meiva' "
    "AND to_jsonb(m)->>'write_lease_id' IS NULL "
    "AND to_jsonb(m)->>'runtime_activation_version' IS NULL "
    "AND i.status='claimed' AND i.payload->>'native_claim_lease' IS NULL "
    "AND (i.kind='chat' OR (%s AND i.kind IN ('system_note', 'heartbeat'))) "
    "RETURNING i.id, i.kind, i.content, "
    "EXTRACT(EPOCH FROM (now() - i.created_at))::float8 AS age_s"
)
