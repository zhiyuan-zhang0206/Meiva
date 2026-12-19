import pytest
from pydantic import ValidationError

from base.host.net.peer_exchange import (
    NOT_HOME_STATUS,
    HostQuiesceReply,
    HostQuiesceRequest,
    PeerErrorReply,
    PeerNotHomeReply,
)


def test_peer_error_and_not_home_bodies_are_strict() -> None:
    assert NOT_HOME_STATUS == 421
    assert PeerErrorReply(error="refused").model_dump_json() == '{"error":"refused"}'
    assert (
        PeerNotHomeReply(host_node="laptop-air").model_dump_json()
        == '{"code":"not_home","host_node":"laptop-air"}'
    )
    assert PeerNotHomeReply().model_dump(mode="json") == {
        "code": "not_home",
        "host_node": None,
    }
    with pytest.raises(ValidationError):
        _ = PeerErrorReply.model_validate_json("{}")
    with pytest.raises(ValidationError):
        _ = PeerErrorReply.model_validate_json('{"error":"x","code":"not_home"}')
    with pytest.raises(ValidationError):
        _ = PeerNotHomeReply.model_validate_json('{"code":"other"}')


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
