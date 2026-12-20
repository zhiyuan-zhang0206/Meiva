from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.daemon.http_transport import start_daemon_http
from meiva_meta_harness.fleet.ops.bundle_download import stream_bundle_to_disk
from meiva_meta_harness.fleet.ops.peer_routes import PeerDeployService, build_deploy_route_table
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.contracts import HostLayout
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink, safe_extract_tar_gz
from meiva_meta_harness.host_deploy.staging import (
    copy_local_bundle,
    ensure_disk_headroom,
)
from meiva_meta_harness.host_deploy.wire import DEPLOY_BUNDLE_PATH, DeployActionRequest

_COMMIT = "c1d2e3f4a5b60718293a4b5c6d7e8f9012345678"


def _make_tar_gz_bytes(
    entries: dict[str, bytes], *, symlink: tuple[str, str] | None = None
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in entries.items():
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(content)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(content))
        if symlink is not None:
            link_name, target = symlink
            s_info = tarfile.TarInfo(name=link_name)
            s_info.type = tarfile.SYMTYPE
            s_info.linkname = target
            tf.addfile(s_info)
    return buf.getvalue()


def _stage_records(doc: dict[str, object]) -> list[dict[str, object]]:
    return TypeAdapter(list[dict[str, object]]).validate_python(doc["stages"])


async def _wait_ready(client: httpx.AsyncClient, port: int) -> None:
    for _ in range(100):
        with suppress(httpx.RequestError):
            resp = await client.get(f"http://127.0.0.1:{port}/healthz")
            if resp.status_code == 200:
                return
        await asyncio.sleep(0.02)
    pytest.fail("peer listener did not become ready")


def test_safe_extract_tar_gz_rejects_escapes(tmp_path: Path) -> None:
    traversal = tmp_path / "traversal.tar.gz"
    _ = traversal.write_bytes(_make_tar_gz_bytes({"../evil.txt": b"nope"}))
    with pytest.raises(ValueError, match="escapes"):
        safe_extract_tar_gz(traversal, tmp_path / "out1")

    abs_tar = tmp_path / "abs.tar.gz"
    _ = abs_tar.write_bytes(_make_tar_gz_bytes({"/var/evil.txt": b"nope"}))
    with pytest.raises(ValueError, match="Unsafe tar member"):
        safe_extract_tar_gz(abs_tar, tmp_path / "out2")

    sym_escape = tmp_path / "sym.tar.gz"
    _ = sym_escape.write_bytes(
        _make_tar_gz_bytes({"ok.txt": b"hi"}, symlink=("sub/link", "../../outside"))
    )
    with pytest.raises(ValueError, match="escapes"):
        safe_extract_tar_gz(sym_escape, tmp_path / "out3")


def test_ensure_disk_headroom_reclaims_staging_and_preserves_releases(tmp_path: Path) -> None:
    layout = HostLayout(tmp_path / "host")
    for name in ("rel-1", "rel-2", "rel-3", "rel-4"):
        (layout.releases_dir / name / "source").mkdir(parents=True)
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-1")
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-2")
    (layout.deploy_staging_dir / "rel-old").mkdir(parents=True)

    # First call sees 100 MiB (too small), pruning brings it to 3000 MiB.
    def fake_disk_free(_path: Path) -> int:
        if (layout.deploy_staging_dir / "rel-old").exists():
            return 100 * 1024 * 1024
        return 3000 * 1024 * 1024

    ensure_disk_headroom(layout, min_free_mb=1024, disk_free_bytes=fake_disk_free)
    assert (layout.releases_dir / "rel-3").exists()
    assert (layout.releases_dir / "rel-1").exists()
    assert (layout.releases_dir / "rel-2").exists()
    assert not (layout.deploy_staging_dir / "rel-old").exists()

    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        ensure_disk_headroom(
            layout,
            min_free_mb=1024,
            disk_free_bytes=lambda _p: 50 * 1024 * 1024,
        )


async def test_stream_bundle_via_filebody_and_verify_sha(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    ctrl_home = tmp_path / "ctrl"
    ctrl_home.mkdir()
    token_file = ctrl_home / "cluster-token"
    token = "cluster-token-for-bundle-streaming-0123456789"  # noqa: S105
    _ = token_file.write_text(token)
    token_file.chmod(0o600)

    rel_id = f"rel-{_COMMIT[:10]}"
    # > 256 KiB payload so http_transport streams multiple 64 KiB chunks via FileBody.
    big_blob = b"meiva-bundle-chunk-" * 16_000
    tar_bytes = _make_tar_gz_bytes(
        {"meiva_meta_harness/agent_host/invocation/host_runtime/__init__.py": big_blob}
    )
    expected_sha = hashlib.sha256(tar_bytes).hexdigest()
    artifact = ctrl_home / "state" / "deploy-artifacts" / rel_id / "full.bundle"
    artifact.parent.mkdir(parents=True)
    _ = artifact.write_bytes(tar_bytes)

    svc = PeerDeployService(
        host_home=ctrl_home,
        config_path=ctrl_home / "host.json",
        user_home=tmp_path,
        local_node="air",
        port=18281,
        uid=501,
        deploy_config=LocalDeployConfig(
            python_bin=tmp_path / "python",
            uv_bin=tmp_path / "uv",
            host_label="io.meiva.host.air",
            host=HostUnitConfig(browser_session_db=ctrl_home / "state" / "sessions.sqlite3"),
        ),
        supervisor=FakeProcessSupervisor(),
        clock=lambda: now,
    )
    table = build_deploy_route_table(svc)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    server = await start_daemon_http(
        host="127.0.0.1",
        port=port,
        health_response=lambda: (200, b'{"ok":true}'),
        extra_routes={("POST", p): h for p, h, _ in table},
        body_limits={("POST", p): lim for p, _, lim in table},
        auth_digests=frozenset({digest}),
    )
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            await _wait_ready(client, port)
            url = httpx.URL(f"http://127.0.0.1:{port}{DEPLOY_BUNDLE_PATH}")

            req = DeployActionRequest(
                target_node="air",
                action="bundle",
                release_id=rel_id,
            )
            dest = tmp_path / "downloaded" / "backend.tar.gz"
            await stream_bundle_to_disk(
                client,
                url,
                req,
                dest,
                expected_sha256=expected_sha,
                expected_bytes=len(tar_bytes),
                bearer_token=token,
            )
            assert dest.read_bytes() == tar_bytes

            # Tampered expected sha fails closed and leaves no output file
            bad_dest = tmp_path / "downloaded" / "bad.tar.gz"
            with pytest.raises(ValueError, match="sha256 mismatch"):
                await stream_bundle_to_disk(
                    client,
                    url,
                    req,
                    bad_dest,
                    expected_sha256="0" * 64,
                    expected_bytes=len(tar_bytes),
                    bearer_token=token,
                )
            assert not bad_dest.exists()
    finally:
        server.close()
        await server.wait_closed()


def test_a_controller_deploying_its_own_host_copies_its_staged_bundle_checked(
    tmp_path: Path,
) -> None:
    data = b"bundle bytes" * 100
    source, dest = tmp_path / "artifacts" / "full.bundle", tmp_path / "staging" / "full.bundle"
    source.parent.mkdir()
    _ = source.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    copy_local_bundle(source, dest, expected_sha256=digest, expected_bytes=len(data))
    assert dest.read_bytes() == data
    dest.unlink()
    with pytest.raises(ValueError, match="sha256 mismatch"):
        copy_local_bundle(source, dest, expected_sha256="0" * 64, expected_bytes=len(data))
    with pytest.raises(ValueError, match="byte count"):
        copy_local_bundle(source, dest, expected_sha256=digest, expected_bytes=1)
    assert not dest.exists() and not dest.with_name("full.bundle.part").exists()
