"""The SDK entry refuses an invalid session TTL before it asks the agent host for a session."""

import pytest

import meiva


def test_sessions_new_rejects_invalid_ttl() -> None:
    with pytest.raises(ValueError, match="ttl"):
        meiva.shell.sessions.new("test-invalid", ttl=0.0)
