# meiva:note
# Checks both MMHR message formats, source validation, and the body offset.
# meiva:link meiva_harness/agent/messages/docs/message-format.md

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from base.agents.messages.envelope import (
    inbound_body,
    sender_class,
    validate_source,
    wrap_inbound,
)
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.lm.system_note import unwrap_system_note, wrap_system_note

_TIMEZONE = "America/Los_Angeles"
_TIMESTAMP = "[2026-05-06 Wed 14:32:05]"
_TS = _TIMESTAMP  # shorthand


def _fixed_now() -> datetime:
    return datetime(2026, 5, 6, 14, 32, 5, tzinfo=ZoneInfo(_TIMEZONE)).astimezone(UTC)


def _make_clock(*, now: Callable[[], datetime] = _fixed_now) -> Clock:
    return Clock(
        ClockConfig(
            timezone=_TIMEZONE,
            authoritative_timezone=None,
        ),
        timers=SYSTEM_TIMERS,
        now=now,
    )


_ENVELOPE_INPUTS = TimestampPolicy.from_clock(_make_clock(), timestamps_enabled=True)
_NO_TIMESTAMPS_INPUTS = TimestampPolicy.from_clock(_make_clock(), timestamps_enabled=False)


def _note(body: str) -> str:
    return f"<system_note>\n{body}\n</system_note>"


def _bg_note(body: str) -> str:
    return f"<background-task-notification>\n{body}\n</background-task-notification>"


class TestUserSource:
    """`source='user'` —— the human user (the UI). Wraps as a bare "[ts]" header."""

    def test_user(self) -> None:
        assert wrap_inbound("hi", "user", inputs=_ENVELOPE_INPUTS) == f"{_TS}\n\nhi"


class TestSystemSource:
    def test_system_wrapped_in_note_tags(self) -> None:
        assert wrap_inbound(
            "\u8bf7\u68b3\u7406\u5e76\u8c03 meiva.compact", "system", inputs=_ENVELOPE_INPUTS
        ) == _note(f"Notice from MMHR {_TS}:\n\n" + "\u8bf7\u68b3\u7406\u5e76\u8c03 meiva.compact")

    def test_system_subtype_wrapped_in_note_tags(self) -> None:
        assert wrap_inbound("raw msg", "system:health_check", inputs=_ENVELOPE_INPUTS) == _note(
            f"Notice from MMHR (health check) {_TS}:\n\nraw msg"
        )

    def test_plain_peer_header_preserves_a_literal_closing_tag_in_the_body(self) -> None:
        header = "Agent 7:\n\n"
        body = "The literal closing tag is on this last line:\n</system_note>"
        assert inbound_body(header + body, source="agent:7", body_start=len(header)) == body

    def test_wrap_unwrap_round_trip(self) -> None:
        # meiva:note
        # A standalone note round-trips through the one constructor and its reader; text
        # that never carried tags (stored history) comes back unchanged.
        # meiva:link meiva_harness/agent/messages/docs/message-format.md
        assert unwrap_system_note(wrap_system_note("line one\nline two")) == "line one\nline two"
        assert unwrap_system_note("[system] old note") == "[system] old note"
        assert wrap_system_note("x") == "<system_note>\nx\n</system_note>"


class TestAgentPrefix:
    """`source='agent:N'` — message sent by a peer agent. Includes sender id so the
    receiver knows which peer is talking to it (telling apart multiple children)."""

    def test_agent_prefix_includes_sender_id(self) -> None:
        assert wrap_inbound("hi", "agent:42", inputs=_ENVELOPE_INPUTS) == _note(
            f"Peer message from agent #42 {_TS}:\n\nhi"
        )


# ---- watcher:N -------------------------------------------------------------


class TestWatcherPrefix:
    """`source='watcher:N'` — an inbound delivered from a watcher session (a
    scheduled fire or its exit notice), N is the watcher's session id."""

    def test_watcher_wrap_includes_id(self) -> None:
        assert wrap_inbound("disk 90%", "watcher:42", inputs=_ENVELOPE_INPUTS) == _bg_note(
            f"Watcher notice from MMHR watcher #42 {_TS}:\n\ndisk 90%"
        )

    def test_schedule_source_is_valid(self) -> None:
        validate_source("schedule:7")  # no raise
        assert wrap_inbound("consolidate now", "schedule:7", inputs=_ENVELOPE_INPUTS) == _note(
            f"Schedule fire from MMHR schedule #7 {_TS}:\n\nconsolidate now"
        )

    def test_shell_source_is_valid(self) -> None:
        # `shell:N` — the completion notice of a background shell command
        # (meiva.shell.run_background), N is the shell session id.
        validate_source("shell:5")  # no raise
        assert wrap_inbound(
            "build exited with code 0", "shell:5", inputs=_ENVELOPE_INPUTS
        ) == _bg_note(f"Shell notice from MMHR shell session #5 {_TS}:\n\nbuild exited with code 0")

    def test_shell_rejects_non_int(self) -> None:
        import pytest

        for bad in ("shell:abc", "shell:1-build"):
            with pytest.raises(ValueError, match="non-negative-int"):
                validate_source(bad)


class TestUnknownSource:
    def test_unknown_source_raises(self) -> None:
        """Old source without prefix / typo / outside the four categories → ValueError (fail-fast)."""
        with pytest.raises(ValueError, match="Unrecognized inbound source"):
            wrap_inbound("x", "web", inputs=_ENVELOPE_INPUTS)


class TestMessageTimestampsOff:
    """`message_timestamps=False` — strips timestamps from all
    source prefixes, with no trailing space before the colon; the user envelope
    has no label behind the timestamp, so its header disappears entirely."""

    def test_user_no_timestamp(self) -> None:
        assert wrap_inbound("hi", "user", inputs=_NO_TIMESTAMPS_INPUTS) == "hi"


def _local_ts(created: datetime) -> str:
    """The wall-clock the envelope should render `created` at — the same
    conversion `format_timestamp` applies (UTC -> _TIMEZONE),
    computed here from the configured zone so these tests pass under any
    cluster timezone instead of hardcoding America/Los_Angeles."""
    from zoneinfo import ZoneInfo

    local = created.astimezone(ZoneInfo(_TIMEZONE))
    return local.strftime("%Y-%m-%d %a %H:%M:%S")


class TestCreatedAtParameter:
    """`created_at=` parameter — when a real creation time is passed, the
    envelope timestamp uses that wall-clock rather than the current time,
    so the agent sees a chronological timeline even when several messages
    are claimed in one batch."""

    def test_user_with_created_at(self) -> None:
        from datetime import datetime

        created = datetime(2026, 6, 21, 10, 30, 0, tzinfo=UTC)
        out = wrap_inbound("hi", "user", created_at=created, inputs=_ENVELOPE_INPUTS)
        expected = f"[{_local_ts(created)}]"
        assert expected in out
        assert out == f"{expected}\n\nhi"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("user", "user"),
        ("reply", "user"),
        ("agent:5", "agent"),
        ("external_agent:codex", "agent"),
        ("watcher:3", "automation"),
        ("system:compact", "system"),
        (None, "system"),
        ("unknown", "system"),
    ],
)
def test_sender_class_maps_every_source_tag(source: str | None, expected: str) -> None:
    assert sender_class(source) == expected


def test_harness_prompt_tags_wrap_and_unwrap_without_system_note() -> None:
    from base.lm.prompt_tags import HARNESS_XML_TAGS

    names = [tag.name for tag in HARNESS_XML_TAGS]
    assert all("system_note" not in name and "system-note" not in name for name in names)
    for tag in HARNESS_XML_TAGS:
        wrapped = tag.wrap("line one\n<system_note>literal</system_note>")
        assert wrapped.startswith(f"<{tag.name}>\n")
        assert wrapped.endswith(f"\n</{tag.name}>")
        assert tag.unwrap(wrapped) == "line one\n<system_note>literal</system_note>"
