from pathlib import Path

from meiva_meta_harness import cluster


def _rec(tmp_path: Path):
    return cluster.ClusterRecord(
        ports={
            "gateway": 18000,
            "frontend": 18001,
            "memory_indexer": 18006,
            "ops": 18007,
            "browser": 18009,
            "permissions_helper": 18010,
            "postgres": 18011,
            "redis": 18012,
            "pgbouncer": 18013,
            "app": 18015,
            # The birth shape: every slot of the fixed table carries a key.
            "agent_host": 18019,
            "memory_search": 18024,
        },
        gateway_home=str(tmp_path / ".meiva-t1"),
        created_at="x",
    )


def test_per_cluster_base_urls_point_at_own_instance_ports(tmp_path: Path):
    """Every cluster's base URLs are loopback at its recorded pg/redis ports —
    The default (no `data_plane_host` on the record) MUST render exactly this
    local form — the A5 de-hardcoding contract: parameterizing the host source
    is not a behavior change."""
    db, redis = cluster.per_cluster_base_urls(_rec(tmp_path))
    assert db == "postgresql://x@127.0.0.1:18011/postgres"
    assert redis == "redis://127.0.0.1:18012/0"


def test_per_cluster_base_urls_use_record_data_plane_host(tmp_path: Path):
    """A record carrying `data_plane_host` renders its URLs at that host — the
    replaceable source the de-hardcoding exists for (external data plane,
    an earlier Task). Ports and everything else stay the record's own."""
    from dataclasses import replace

    rec = replace(_rec(tmp_path), data_plane_host="10.0.0.7")
    db, redis = cluster.per_cluster_base_urls(rec)
    assert db == "postgresql://x@10.0.0.7:18011/postgres"
    assert redis == "redis://10.0.0.7:18012/0"


def test_per_cluster_base_urls_blank_host_falls_back_to_loopback(tmp_path: Path):
    """An explicitly blank `data_plane_host` is the same as absent: loopback.
    The record is born with "" (or an old record loads without the field at
    all), so the fallback IS the default-behavior contract."""
    from dataclasses import replace

    rec = replace(_rec(tmp_path), data_plane_host="  ")
    db, redis = cluster.per_cluster_base_urls(rec)
    assert db == "postgresql://x@127.0.0.1:18011/postgres"
    assert redis == "redis://127.0.0.1:18012/0"


def test_get_record_round_trip_preserves_data_plane_host(tmp_path: Path):
    """`data_plane_host` lives on a home's own record, inside its start intent:
    round-tripping through `get_record` returns it, and a record with no
    `data_plane_host` key at all (an old on-disk shape) loads with the loopback
    default — the compat rule every existing cluster depends on."""
    import json
    from dataclasses import asdict, replace

    home = tmp_path / ".meiva-t1"
    home.mkdir()
    rec = replace(_rec(tmp_path), data_plane_host="10.0.0.7")
    (home / cluster.INTENT_NAME).write_text(json.dumps({"record": asdict(rec)}))
    assert cluster.get_record(home) == rec
    # A record with no `data_plane_host` key at all loads with the "" default.
    old_shape = asdict(rec)
    del old_shape["data_plane_host"]
    (home / cluster.INTENT_NAME).write_text(json.dumps({"record": old_shape}))
    loaded = cluster.get_record(home)
    assert loaded is not None
    assert loaded.data_plane_host == ""


def test_url_host_reads_host_with_loopback_fallback():
    """`url_host` — the one host-from-URL read the A5 dial sites share: hostname
    when present, 127.0.0.1 when the URL carries none (a defensive floor for a
    hand-written URL; every generated data-plane URL always names a host)."""
    from base.host.net.url_secret import url_host

    assert url_host("postgresql://x@127.0.0.1:5433/postgres") == "127.0.0.1"
    assert url_host("redis://meiva:p@10.0.0.7:6380/0") == "10.0.0.7"
    assert url_host("postgresql://x@/postgres") == "127.0.0.1"
    assert url_host("redis://:6380/0") == "127.0.0.1"
