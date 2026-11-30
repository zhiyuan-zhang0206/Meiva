from __future__ import annotations

from collections.abc import Callable

import zstandard

from base.agents.history.runtime_locators import RecordBodyBatch
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.read import LoadSent, read_sealed_record_bodies
from base.api_contracts.runtime_event import RuntimeBodyState
from base.lm.harness.session.transcript.record_file import (
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
)
from ops.rpc_schemas import RecordBodyBatchResult


def read_record_bodies(
    batch: RecordBodyBatch,
    *,
    start_anchor: str,
    file: RecordFile,
    binding_is_current: Callable[[], bool],
    policy: ReplyPolicy,
    load_sent: LoadSent,
    unread: UnreadRows,
) -> RecordBodyBatchResult:
    pending = RuntimeBodyState.REVISION_PENDING
    try:
        items = read_sealed_record_bodies(
            file,
            batch,
            start_anchor=start_anchor,
            policy=policy,
            render_tool=format_tool_use,
            load_sent=load_sent,
            unread=unread,
        )
    except RecordReadBudgetError:
        return RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.BUDGET_EXHAUSTED)
    except (FileNotFoundError, zstandard.ZstdError):
        return RecordBodyBatchResult.from_batch(batch, pending)
    if items and not binding_is_current():
        items = {}
    return RecordBodyBatchResult.from_batch(batch, pending, items)
