# meiva:note
# Checks both MMH message formats, source validation, and the body offset.
# meiva:link meiva_harness/agent/messages/docs/message-format.md

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from base.agents.messages.envelope import (
    inbound_body,
    inbound_head,
    inbound_tail,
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

    def test_user_preserves_multiline(self) -> None:
        content = "line 1\nline 2\n\nline 4"
        assert wrap_inbound(content, "user", inputs=_ENVELOPE_INPUTS) == f"{_TS}\n\n{content}"

    def test_user_empty_content(self) -> None:
        assert wrap_inbound("", "user", inputs=_ENVELOPE_INPUTS) == f"{_TS}\n\n"

    # meiva:note
    # The old `ui:X` channel namespace is gone — `user` is the only plain
    # human source now. Old forms fail-fast rather than silently wrap as
    # a user message.
    def test_legacy_ui_prefix_now_rejected(self) -> None:
        for bad in ("ui:web", "ui:telegram", "ui:cli", "ui:slack", "ui:page:compare"):
            with pytest.raises(ValueError, match="Unrecognized inbound source"):
                wrap_inbound("hi", bad, inputs=_ENVELOPE_INPUTS)


class TestSystemSource:
    def test_system_wrapped_in_note_tags(self) -> None:
        assert wrap_inbound(
            "\u8bf7\u68b3\u7406\u5e76\u8c03 meiva.compact", "system", inputs=_ENVELOPE_INPUTS
        ) == _note(f"Notice from MMH {_TS}:\n\n" + "\u8bf7\u68b3\u7406\u5e76\u8c03 meiva.compact")

    @pytest.mark.parametrize(
        "source",
        ["system:rollback", "system:restart", "system:compact", "system:health_check"],
    )
    def test_system_subtype_wrapped_in_note_tags(self, source: str) -> None:
        assert wrap_inbound("raw msg", source, inputs=_ENVELOPE_INPUTS) == _note(
            f"Notice from MMH ({source.split(':', 1)[1].replace('_', ' ')}) {_TS}:\n\nraw msg"
        )

    def test_head_and_tail_pair(self) -> None:
        # meiva:note
        # `inbound_head` opens exactly what `inbound_tail` closes, for every system note.
        # meiva:link meiva_harness/agent/messages/docs/message-format.md
        head = inbound_head("system:upload", inputs=_ENVELOPE_INPUTS)
        assert head == f"<system_note>\nNotice from MMH (upload) {_TS}:\n\n"
        assert inbound_tail("system:upload") == "\n</system_note>"
        assert inbound_tail("user") == ""
        assert inbound_tail("agent:5") == "\n</system_note>"

    def test_body_drops_the_closing_tag(self) -> None:
        # meiva:note
        # The body starts at the header length and ends before the close tag, so a reader
        # renders the text alone.
        # meiva:link meiva_harness/agent/messages/docs/message-format.md
        wrapped = wrap_inbound(
            "Uploaded files on m:\n- a.png: /tmp/a.png", "system:upload", inputs=_ENVELOPE_INPUTS
        )
        start = len(inbound_head("system:upload", inputs=_ENVELOPE_INPUTS))
        assert inbound_body(wrapped, source="system:upload", body_start=start) == (
            "Uploaded files on m:\n- a.png: /tmp/a.png"
        )
        assert inbound_body("hi", source="user", body_start=0) == "hi"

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

    @pytest.mark.parametrize(
        "source",
        ["system:rollback", "system:restart", "system:compact", "system:health_check"],
    )
    def test_system_subtype_validates(self, source: str) -> None:
        """validate_source accepts system:<subtype>."""
        validate_source(source)  # no raise


class TestAgentPrefix:
    """`source='agent:N'` — message sent by a peer agent. Includes sender id so the
    receiver knows which peer is talking to it (telling apart multiple children)."""

    def test_agent_prefix_includes_sender_id(self) -> None:
        assert wrap_inbound("hi", "agent:42", inputs=_ENVELOPE_INPUTS) == _note(
            f"Peer message from an agent {_TS}:\n\nhi"
        )

    def test_agent_prefix_with_multiline_content(self) -> None:
        content = "line 1\nline 2"
        assert wrap_inbound(content, "agent:7", inputs=_ENVELOPE_INPUTS) == _note(
            f"Peer message from agent #7 {_TS}:\n\n{content}"
        )

    def test_agent_prefix_not_user_format(self) -> None:
        """agent source must not produce the user envelope's bare "[ts]" header."""
        out = wrap_inbound("x", "agent:1", inputs=_ENVELOPE_INPUTS)
        assert not out.startswith("[")
        assert out.startswith(f"<system_note>\nPeer message from agent #1 {_TS}:")


# ---- watcher:N -------------------------------------------------------------


class TestWatcherPrefix:
    """`source='watcher:N'` — an inbound delivered from a watcher session (a
    scheduled fire or its exit notice), N is the watcher's session id."""

    def test_watcher_wrap_includes_id(self) -> None:
        assert wrap_inbound("disk 90%", "watcher:42", inputs=_ENVELOPE_INPUTS) == _bg_note(
            f"Watcher notice from MMH watcher #42 {_TS}:\n\ndisk 90%"
        )

    def test_watcher_wrap_multiline(self) -> None:
        content = "line 1\nline 2"
        assert wrap_inbound(content, "watcher:7", inputs=_ENVELOPE_INPUTS) == _bg_note(
            f"Watcher notice from MMH watcher #7 {_TS}:\n\n{content}"
        )

    def test_watcher_validate_ok(self) -> None:
        validate_source("watcher:0")  # no raise

    def test_watcher_validate_rejects_non_int(self) -> None:
        import pytest

        with pytest.raises(ValueError, match="non-negative-int"):
            validate_source("watcher:abc")

    def test_schedule_source_is_valid(self) -> None:
        validate_source("schedule:7")  # no raise
        assert wrap_inbound("consolidate now", "schedule:7", inputs=_ENVELOPE_INPUTS) == _note(
            f"Schedule fire from MMH schedule #7 {_TS}:\n\nconsolidate now"
        )

    def test_schedule_rejects_non_int(self) -> None:
        import pytest

        for bad in ("schedule:abc", "schedule:1:expired"):
            with pytest.raises(ValueError, match="non-negative-int"):
                validate_source(bad)

    def test_shell_source_is_valid(self) -> None:
        # `shell:N` — the completion notice of a background shell command
        # (meiva.shell.run_background), N is the shell session id.
        validate_source("shell:5")  # no raise
        assert wrap_inbound(
            "build exited with code 0", "shell:5", inputs=_ENVELOPE_INPUTS
        ) == _bg_note(f"Shell notice from MMH shell session #5 {_TS}:\n\nbuild exited with code 0")

    def test_shell_rejects_non_int(self) -> None:
        import pytest

        for bad in ("shell:abc", "shell:1-build"):
            with pytest.raises(ValueError, match="non-negative-int"):
                validate_source(bad)

    def test_monitor_still_rejected(self) -> None:
        import pytest

        with pytest.raises(ValueError, match="Unrecognized inbound source"):
            validate_source("monitor:1")


class TestUnknownSource:
    @pytest.mark.parametrize("source", ["web", "telegram", "kernel", "eval", "tiktok", ""])
    def test_unknown_source_raises(self, source: str) -> None:
        """Old source without prefix / typo / outside the four categories → ValueError (fail-fast)."""
        with pytest.raises(ValueError, match="Unrecognized inbound source"):
            wrap_inbound("x", source, inputs=_ENVELOPE_INPUTS)

    def test_unknown_source_error_lists_valid_options(self) -> None:
        """error message must list legal source forms so the caller sees correct format at a glance.
        mutmut exposed that the help text (must be 'system' / 'agent:N' / ...) could be
        typo'd / case-changed without this test catching it (PR follow-up)."""
        with pytest.raises(ValueError) as exc_info:
            wrap_inbound("x", "bad", inputs=_ENVELOPE_INPUTS)
        msg = str(exc_info.value)
        # Help text format lock
        assert "must be" in msg
        assert "'system'" in msg
        assert "'system:<subtype>'" in msg
        assert "'agent:N'" in msg
        assert "'user'" in msg
        assert "'watcher:N'" in msg


class TestMessageTimestampsOff:
    """`message_timestamps=False` — strips timestamps from all
    source prefixes, with no trailing space before the colon; the user envelope
    has no label behind the timestamp, so its header disappears entirely."""

    def test_user_no_timestamp(self) -> None:
        assert wrap_inbound("hi", "user", inputs=_NO_TIMESTAMPS_INPUTS) == "hi"

    def test_agent_no_timestamp(self) -> None:
        assert wrap_inbound("hi", "agent:5", inputs=_NO_TIMESTAMPS_INPUTS) == _note(
            "Peer message from agent #5:\n\nhi"
        )

    def test_watcher_no_timestamp(self) -> None:
        assert wrap_inbound("hi", "watcher:7", inputs=_NO_TIMESTAMPS_INPUTS) == _bg_note(
            "Watcher notice from MMH watcher #7:\n\nhi"
        )

    def test_system_title_remains_when_timestamps_are_off(self) -> None:
        assert wrap_inbound("raw", "system", inputs=_NO_TIMESTAMPS_INPUTS) == _note(
            "Notice from MMH:\n\nraw"
        )
        assert wrap_inbound("raw", "system:rollback", inputs=_NO_TIMESTAMPS_INPUTS) == _note(
            "Notice from MMH (rollback):\n\nraw"
        )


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

    def test_agent_with_created_at(self) -> None:
        from datetime import datetime

        created = datetime(2026, 6, 21, 14, 0, 0, tzinfo=UTC)
        out = wrap_inbound("hey", "agent:5", created_at=created, inputs=_ENVELOPE_INPUTS)
        expected = f"[{_local_ts(created)}]"
        assert expected in out
        assert out == _note(f"Peer message from agent #5 {expected}:\n\nhey")

    def test_without_created_at_uses_now(self) -> None:
        """When created_at is None, fallback to now_timestamp (existing behavior)."""
        out = wrap_inbound("hi", "user", inputs=_ENVELOPE_INPUTS)
        assert _TIMESTAMP in out  # frozen by fixture

    def test_system_uses_created_at(self) -> None:
        from datetime import datetime

        created = datetime(2026, 1, 1, tzinfo=UTC)
        expected = f"[{_local_ts(created)}]:\n\nraw"
        assert wrap_inbound("raw", "system", created_at=created, inputs=_ENVELOPE_INPUTS) == _note(
            f"Notice from MMH {expected}"
        )
        assert wrap_inbound(
            "raw", "system:rollback", created_at=created, inputs=_ENVELOPE_INPUTS
        ) == _note(f"Notice from MMH (rollback) {expected}")

    def test_watcher_with_created_at(self) -> None:
        from datetime import datetime

        created = datetime(2026, 6, 21, 20, 0, 0, tzinfo=UTC)
        out = wrap_inbound("alert", "watcher:7", created_at=created, inputs=_ENVELOPE_INPUTS)
        assert f"[{_local_ts(created)}]" in out


class TestCreatedAtWithTimestampsOff:
    """When message_timestamps is off, created_at doesn't add a ts either."""

    def test_user_no_ts_even_with_created_at(self) -> None:
        from datetime import datetime

        created = datetime(2026, 6, 21, 10, 0, 0, tzinfo=UTC)
        assert wrap_inbound("hi", "user", created_at=created, inputs=_NO_TIMESTAMPS_INPUTS) == "hi"

    def test_agent_no_ts_even_with_created_at(self) -> None:
        from datetime import datetime

        created = datetime(2026, 6, 21, 10, 0, 0, tzinfo=UTC)
        assert wrap_inbound(
            "hi", "agent:5", created_at=created, inputs=_NO_TIMESTAMPS_INPUTS
        ) == _note("Peer message from agent #5:\n\nhi")


class TestWeekdayAlwaysShown:
    """The weekday reaches the `created_at` path too.

    Production inbound rows always carry a creation time, so that path — not
    the `now_timestamp` fallback — is the one every user message takes. The
    weekday must agree across inbound, exec output and lifecycle markers.
    """

    @staticmethod
    def _wrap() -> str:
        from datetime import datetime

        # UTC 10:30 on a Sunday — the weekday name is Sunday in every zone
        # within +-11h of UTC, so this exercises the %a slot regardless of
        # the configured timezone.
        created = datetime(2026, 6, 21, 10, 30, 0, tzinfo=UTC)
        inputs = TimestampPolicy.from_clock(_make_clock(), timestamps_enabled=True)
        return wrap_inbound("hi", "user", created_at=created, inputs=inputs)

    def test_weekday_is_present(self) -> None:
        from datetime import datetime

        created = datetime(2026, 6, 21, 10, 30, 0, tzinfo=UTC)
        assert self._wrap() == f"[{_local_ts(created)}]\n\nhi"
        assert " Sun " in self._wrap()

    def test_no_timezone_suffix(self) -> None:
        """No `%Z` — the timezone is declared once, in the
        standing context note (`meiva_harness.input_composer.prompt.context_notes.timezone_note`),
        not repeated on every stamp. `_TIMEZONE` is
        cluster-pinned, so the suffix was a constant, and an ambiguous one
        (`PDT` vs `PST` for one unchanged setting; `CST` for two zones)."""
        out = self._wrap()
        assert "PDT" not in out and "PST" not in out
        assert out.endswith(":00]\n\nhi")

    def test_created_at_and_now_agree(self) -> None:
        """Both producers render one shape — the docstring claim, enforced.

        `now_timestamp` is unmocked here (the autouse freeze is undone) so the
        two real code paths are compared against each other.
        """
        import re
        from datetime import datetime

        inputs = TimestampPolicy.from_clock(
            _make_clock(now=lambda: datetime.now(UTC)), timestamps_enabled=True
        )
        shape = r"^\[\d{4}-\d{2}-\d{2} [A-Z][a-z]{2} \d{2}:\d{2}:\d{2}\]$"
        for out in (
            wrap_inbound("hi", "user", inputs=inputs),
            wrap_inbound("hi", "user", created_at=datetime.now(UTC), inputs=inputs),
        ):
            assert re.match(shape, out.split("\n")[0]), out


@pytest.mark.parametrize(
    "source",
    ["user", "agent:5", "watcher:3", "shell:9", "schedule:4", "system", "system:x"],
)
def test_inbound_head_and_tail_bracket_the_content(source: str) -> None:
    # meiva:note
    # The head is exactly what precedes the content (its length is the recorded body offset)
    # and the tail exactly what follows it.
    # meiva:link meiva_harness/agent/messages/docs/message-format.md
    at = datetime(2026, 10, 4, 3, 0, 0, tzinfo=UTC)
    head = inbound_head(source, created_at=at, inputs=_ENVELOPE_INPUTS)
    tail = inbound_tail(source)
    assert (
        wrap_inbound("BODY", source, created_at=at, inputs=_ENVELOPE_INPUTS) == head + "BODY" + tail
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("user", "user"),
        ("reply", "user"),
        ("agent:5", "agent"),
        ("external_agent:codex", "agent"),
        ("external_agent:codex:laptop-2", "agent"),
        ("watcher:3", "automation"),
        ("shell:9", "automation"),
        ("schedule:4", "automation"),
        ("system", "system"),
        ("system:compact", "system"),
        (None, "system"),
        ("", "system"),
        ("unknown", "system"),
    ],
)
def test_sender_class_maps_every_source_tag(source: str | None, expected: str) -> None:
    assert sender_class(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "user",
        "reply",
        "agent:5",
        "external_agent:codex:laptop-2",
        "watcher:3",
        "shell:9",
        "schedule:4",
        "system",
        "system:compact",
    ],
)
def test_every_writable_source_has_a_real_category(source: str) -> None:
    validate_source(source)
    if source in ("user", "reply"):
        assert sender_class(source) == "user"
    else:
        assert sender_class(source) in {"agent", "automation", "system"}
        assert sender_class(source) != "user"


def test_harness_prompt_tags_wrap_and_unwrap_without_system_note() -> None:
    from base.lm.prompt_tags import HARNESS_XML_TAGS, unwrap_harness_tag

    names = [tag.name for tag in HARNESS_XML_TAGS]
    assert all("system_note" not in name and "system-note" not in name for name in names)
    for tag in HARNESS_XML_TAGS:
        wrapped = tag.wrap("line one\n<system_note>literal</system_note>")
        assert wrapped.startswith(f"<{tag.name}>\n")
        assert wrapped.endswith(f"\n</{tag.name}>")
        assert unwrap_harness_tag(wrapped) == "line one\n<system_note>literal</system_note>"
    assert unwrap_harness_tag("<system_note>\nkeep\n</system_note>") == (
        "<system_note>\nkeep\n</system_note>"
    )
    assert unwrap_harness_tag("plain text") == "plain text"
