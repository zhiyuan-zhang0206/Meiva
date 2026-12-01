"""SQL contracts shared by lifecycle admission and inbound claims."""

from typing import LiteralString

from base.agents.messages.inbound import not_passive_inbound

COMPLETED_TERMINATE: LiteralString = (
    "t.kind = 'terminate' AND t.status = 'done' "
    "AND t.payload->'lifecycle_result' IS NULL "
    "AND t.payload->>'consumed_without_execution' IS DISTINCT FROM 'true'"
)


def after_external_terminate(alias: LiteralString) -> LiteralString:
    """Fence old work after external termination and preserve self-terminate handoff."""
    return (
        f"NOT EXISTS (SELECT 1 FROM inbound_messages t "  # noqa: S608
        f"WHERE t.agent_id = {alias}.agent_id AND t.id > {alias}.id "
        f"AND t.source <> 'self' AND {COMPLETED_TERMINATE})"
    )


def pending_wake_inbound(alias: LiteralString) -> LiteralString:
    return (
        f"{alias}.status = 'pending' AND {alias}.claimed_at IS NULL "
        f"AND {alias}.kind <> 'heartbeat' "
        f"AND {not_passive_inbound(alias)} AND {after_external_terminate(alias)}"
    )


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
