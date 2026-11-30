from __future__ import annotations

from base.agents.messages.termination_notice import (
    TERMINATION_MESSAGE_PAYLOAD_KEY,
    terminate_accepted_text,
    termination_message_of,
)


def test_termination_message_extraction() -> None:
    assert termination_message_of(None, None) is None
    assert termination_message_of("", {}) is None
    assert termination_message_of("   ", {TERMINATION_MESSAGE_PAYLOAD_KEY: "   "}) is None
    assert termination_message_of("", {TERMINATION_MESSAGE_PAYLOAD_KEY: 123}) is None
    assert termination_message_of("", {TERMINATION_MESSAGE_PAYLOAD_KEY: "  done  "}) == "done"
    assert termination_message_of("  from self  ", {TERMINATION_MESSAGE_PAYLOAD_KEY: "other"}) == (
        "from self"
    )


def test_terminate_accepted_text_preserves_bare_and_messaged_forms() -> None:
    assert terminate_accepted_text("user") == "Termination was accepted from user"
    assert terminate_accepted_text("self") == "Termination was accepted from yourself"
    assert terminate_accepted_text("self", "   ") == "Termination was accepted from yourself"
    assert (
        terminate_accepted_text("self", "  PR ready  ")
        == "Termination was accepted from yourself: PR ready"
    )
    assert (
        terminate_accepted_text("agent:405", "done")
        == "Termination was accepted from agent:405: done"
    )
