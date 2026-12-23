import pytest
from pydantic import ValidationError

from meiva_meta_harness.fleet.user.user_wire import (
    PeerNotificationsReply,
    PeerNotificationsRequest,
)
from meiva_meta_harness.host.net.peer_exchange import (
    HostQuiesceReply,
    HostQuiesceRequest,
    PeerErrorReply,
)


def test_peer_error_bodies_are_strict() -> None:
    assert PeerErrorReply(error="refused").model_dump_json() == '{"error":"refused"}'
    with pytest.raises(ValidationError):
        _ = PeerErrorReply.model_validate_json("{}")
    with pytest.raises(ValidationError):
        _ = PeerErrorReply.model_validate_json('{"error":"x","code":"refused"}')


def test_quiesce_request_and_reply_are_strict() -> None:
    assert HostQuiesceRequest.model_validate_json("{}").model_dump() == {
        "timeout_s": 0.0,
        "status_only": False,
    }
    assert HostQuiesceRequest.model_validate_json('{"timeout_s": 5}').timeout_s == 5.0
    for raw in (
        '{"extra": 1}',
        '{"timeout_s": -1}',
        '{"timeout_s": "5"}',
        '{"status_only": "yes"}',
    ):
        with pytest.raises(ValidationError):
            _ = HostQuiesceRequest.model_validate_json(raw)
    reply = HostQuiesceReply(
        ok=True,
        quiescing=False,
        drained=True,
        running_turns=0,
        ready_at="2026-12-16T12:00:00+00:00",
        quiesce_started_at=None,
    )
    assert HostQuiesceReply.model_validate_json(reply.model_dump_json()) == reply
    with pytest.raises(ValidationError):
        _ = HostQuiesceReply.model_validate_json(
            '{"ok":true,"quiescing":false,"drained":true,"running_turns":-1}'
        )


def test_notification_peer_request_and_reply_are_strict_owner_models() -> None:
    request = PeerNotificationsRequest(ingress="air")
    assert request.wire() == b'{"ingress":"air"}'
    assert PeerNotificationsRequest.model_validate_json(request.wire()) == request
    for raw in ("{}", '{"ingress":"air","focus":"7"}', '{"ingress":1}'):
        with pytest.raises(ValidationError):
            _ = PeerNotificationsRequest.model_validate_json(raw)
    reply = PeerNotificationsReply(node="air", notifications=())
    assert reply.wire() == b'{"node":"air","notifications":[]}'
    assert PeerNotificationsReply.model_validate_json(reply.wire()) == reply
    with pytest.raises(ValidationError):
        _ = PeerNotificationsReply.model_validate_json('{"node":"air","notifications":[],"x":1}')
