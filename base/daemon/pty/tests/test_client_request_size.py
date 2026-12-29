"""The client refuses the request the service would hang up on, and no smaller one."""

from __future__ import annotations

from pathlib import Path

import pytest

from base.daemon.pty import client
from base.daemon.pty.wire import protocol
from base.paths.tests.homes import short_unit_home as short_unit_home


def test_a_request_the_service_cannot_read_is_refused_before_dialing(unit_home: Path) -> None:
    nobody = unit_home / "s"  # what is dialed there finds no service
    empty = len(protocol.encode({"id": 1, "method": "has", "name": ""}).rstrip(b"\n"))
    largest = "x" * (protocol.MAX_REQUEST_BYTES - empty)
    with pytest.raises(client.ServiceDownError):
        _ = client.request("has", socket_path=nobody, name=largest)
    with pytest.raises(
        client.ServiceError, match=f"at most {protocol.MAX_REQUEST_BYTES} bytes"
    ) as refused:
        _ = client.request("has", socket_path=nobody, name=largest + "x")
    assert refused.value.code == protocol.BAD_REQUEST
