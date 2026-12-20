"""Read final Meiva Harness checkpoints for reply and per-call usage projection."""

from collections.abc import Sequence
from datetime import datetime
from typing import TypedDict

from base.db.sqlite.schemas.meiva_harness import MEIVA_HARNESS_DB
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from services.agent_runner.agent_host.invocation.projected_turn import TurnObservation
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.meiva_harness.record import (
    CheckpointReference,
    read_harness_result,
    read_harness_turn_messages,
)

from ..interactions.usage_ledger import extract_meiva_harness_messages_usage


class _CheckpointIdentity(TypedDict):
    session_id: str
    provider_turn_id: str
    evidence_ref: str


def meiva_evidence(
    profile: RecordProfile,
    observation: TurnObservation,
    inbox_ids: Sequence[int],
    now: datetime,
    prices: PriceBook | None,
) -> tuple[str | None, tuple[HostUsageRow, ...]]:
    database = profile.meiva_database
    result = observation.result
    if database is None or result.checkpoint_id is None or not inbox_ids:
        raise ValueError("Meiva Harness observation has no final checkpoint source")
    book = prices if prices is not None else PriceBook(load_archive(), {})
    reply: str | None = None
    rows: dict[str, HostUsageRow] = {}
    with MEIVA_HARNESS_DB.read(database, timeout_s=5.0) as harness:
        for inbox_id in reversed(tuple(inbox_ids)):
            reference = CheckpointReference(checkpoint_id=result.checkpoint_id, inbox_id=inbox_id)
            args: _CheckpointIdentity = {
                "session_id": result.session_id,
                "provider_turn_id": result.provider_turn_id,
                "evidence_ref": reference.model_dump_json(),
            }
            _, text = read_harness_result(harness, **args)
            if reply is None:
                reply = text
            messages = read_harness_turn_messages(harness, **args)
            for row in extract_meiva_harness_messages_usage(
                messages,
                session_id=result.session_id,
                inbox_id=inbox_id,
                prices=book,
                fallback_model=profile.fallback_model,
                fallback_time=now,
            ):
                _ = rows.setdefault(row.call_id, row)
    return reply, tuple(rows.values())
