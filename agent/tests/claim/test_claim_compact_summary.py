"""A replacement compaction summary keeps its classifier."""

from base.agents.messages.timestamp_policy import TimestampPolicy


def test_replacement_summary_keeps_its_classifier_with_both_timestamp_states() -> None:
    from datetime import UTC, datetime

    from agent.graph.claim.node import CLAIM
    from agent.graph.hooks.compact import build_compact_transition
    from agent.messages import COMPACT_SUMMARY_HEADER
    from base.agents.messages.kwargs import is_compact_summary_text

    at = datetime(2026, 11, 14, 8, 5, 51, tzinfo=UTC)
    for enabled in (False, True):
        policy = TimestampPolicy(enabled, "Asia/Shanghai", True, at)
        transition = build_compact_transition(
            "Remember the whole body.", resume=CLAIM, inputs=policy
        )
        message = transition["context_reset"].tail[0]
        prefix = "[2026-11-14 Sat 16:05:51] " if enabled else ""
        assert (
            message.content
            == f"<system_note>\n{COMPACT_SUMMARY_HEADER}\n\n{prefix}Remember the whole body.\n</system_note>"
        )
        assert isinstance(message.content, str)
        assert is_compact_summary_text(message.content)
