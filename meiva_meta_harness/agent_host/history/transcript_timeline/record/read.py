from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from meiva_meta_harness.agent_host.history.transcript_timeline.items import ReplyPolicy
from meiva_meta_harness.agent_host.history.transcript_timeline.project import (
    Projected,
    RecordProjector,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.record.harness import (
    entry_reader,
    wire_id,
)

# meiva:note
# The projection of one span of a CLI's record rows into timeline items.
# meiva:link base/lm/harness/docs/transcript-projection.md


def project_record_rows(
    rows: Sequence[FileRow],
    *,
    harness: str,
    policy: ReplyPolicy,
    render_tool: Callable[[str, Mapping[str, object]], str],
    sent: Mapping[str, Sequence[TimelineItem]],
    unread: UnreadRows,
) -> Projected:
    """Project a record span with the inputs independently proved to belong to it."""
    projector = RecordProjector(
        policy=policy,
        render_tool=render_tool,
        wire_id=lambda key: wire_id(harness, key),
    )
    for key, items in sent.items():
        projector.register(key, items)
    return projector.feed(entry_reader(harness, unread).entries(rows))
