import json

import pytest

from meiva_meta_harness.fleet.user.user_relay import file_peer_failure
from meiva_meta_harness.host.net.peer_exchange import PeerTimeoutError, PeerUnreachableError


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (PeerUnreachableError(), 503, "file_host_unreachable"),
        (PeerTimeoutError(), 504, "file_host_timeout"),
        (ConnectionError("cut off"), 502, "file_host_failed"),
    ],
)
def test_a_file_is_refused_with_what_went_wrong(error: Exception, status: int, code: str) -> None:
    answered, body, _ = file_peer_failure(error)
    assert (answered, json.loads(body)) == (status, {"code": code})
