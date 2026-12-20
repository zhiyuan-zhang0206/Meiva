"""Stage a replayable quota refusal through the ordinary inbox."""

from collections.abc import Sequence
from sqlite3 import Connection
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_local import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    QUOTA_RETRY_KIND,
    QUOTA_RETRY_PREFIX,
)
from meiva_meta_harness.domain.inbox import sqlite_store
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    Insert,
    OperationKey,
    decide_inbound,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact


def stage_quota_retry(conn: Connection, agent: UUID, facts: Sequence[HostInboundFact]) -> None:
    for fact in facts:
        if fact.kind not in CHAT_INBOUND_KINDS or fact.kind == HARNESS_HANDOFF_KIND:
            continue
        original = (
            fact.receipt.operation_key.value.removeprefix(QUOTA_RETRY_PREFIX).split(":")[0]
            if fact.kind == QUOTA_RETRY_KIND
            else str(fact.receipt.inbox_id)
        )
        request = InboundRequest(
            agent,
            fact.receipt.principal,
            OperationKey(f"{QUOTA_RETRY_PREFIX}{original}:{fact.receipt.inbox_operation_id}"),
            QUOTA_RETRY_KIND,
            fact.content,
            fact.payload_json,
            delivery=fact.delivery,
        )
        receipt = sqlite_store.read_receipt(conn, agent, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request)
        if isinstance(decision, Insert):
            _ = sqlite_store.insert_inbound(conn, request, digest=request_digest(request))
