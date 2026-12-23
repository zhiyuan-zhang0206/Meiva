import random
from base64 import urlsafe_b64decode

from base.host.net.auth import (
    bearer_header,
    new_session_id,
    verify_bearer,
)


def test_bearer_header_shape() -> None:
    assert bearer_header("s3cret") == {"Authorization": "Bearer s3cret"}


def test_verify_accepts_matching_bearer() -> None:
    assert verify_bearer("Bearer s3cret", "s3cret") is True


def test_verify_rejects_wrong_secret() -> None:
    assert verify_bearer("Bearer wrong", "s3cret") is False


def test_verify_rejects_missing_header() -> None:
    assert verify_bearer(None, "s3cret") is False


def test_verify_rejects_malformed_scheme() -> None:
    assert verify_bearer("s3cret", "s3cret") is False
    assert verify_bearer("Basic s3cret", "s3cret") is False


def test_verify_fails_closed_on_empty_secret() -> None:
    assert verify_bearer("Bearer ", "") is False
    assert verify_bearer("Bearer ", "") is False


def test_header_then_verify_roundtrip() -> None:
    h = bearer_header("round-trip-secret")
    assert verify_bearer(h["Authorization"], "round-trip-secret") is True


def test_new_session_id_is_random_urlsafe_32_bytes() -> None:
    first = new_session_id(random.SystemRandom())
    second = new_session_id(random.SystemRandom())

    assert first != second
    assert "=" not in first
    padded = first + "=" * (-len(first) % 4)
    assert len(urlsafe_b64decode(padded)) == 32
