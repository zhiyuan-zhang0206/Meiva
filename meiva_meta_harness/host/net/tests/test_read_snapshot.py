from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S


def test_peer_snapshot_deadline() -> None:
    assert SNAPSHOT_TIMEOUT_S == 4.0
