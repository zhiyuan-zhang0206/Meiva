from collections.abc import Sequence

from base.api_contracts.conversation.live_timeline import LiveCliTurn, LiveTimelineEntry


def assert_attached_timeline_rows(entries: Sequence[LiveTimelineEntry | LiveCliTurn]) -> None:
    assert len({entry.timeline_key for entry in entries}) == len(entries) == 4
    assert [entry.reply for entry in entries if entry.reply] == ["Moved public body"]
    native = [entry for entry in entries if isinstance(entry, LiveTimelineEntry)]
    payloads = [part.payload for entry in native for part in entry.native_items or ()]
    assert payloads == ["Native private note", "Native private input"] and all(
        not part.user_facing for entry in native for part in entry.native_items or ()
    )


def assert_private_attached_rows(entries: Sequence[LiveTimelineEntry | LiveCliTurn]) -> None:
    assert all(
        not isinstance(entry, LiveTimelineEntry) or entry.native_items is None for entry in entries
    )
