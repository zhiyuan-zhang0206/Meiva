from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import NodeKey
from base.daemon.http_transport import start_daemon_http
from base.native_process.loaded_commit import RELEASE_RECORD
from services.agent_runner.host_deploy.config import LocalDeployConfig
from services.agent_runner.host_deploy.contracts import HostLayout
from services.agent_runner.host_deploy.fs_ops import (
    atomic_symlink,
    safe_extract_tar_gz,
)
from services.agent_runner.host_deploy.peer_routes import (
    PeerDeployService,
    build_deploy_route_table,
)
from services.agent_runner.host_deploy.staging import (
    ensure_disk_headroom,
    prepare_peer_release,
    stream_bundle_to_disk,
)
from services.agent_runner.host_deploy.wire import (
    DEPLOY_BUNDLE_PATH,
    DeployActionRequest,
    ReleaseAnnouncement,
    sign_deploy_action,
)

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


def test_ensure_disk_headroom_prunes_old_releases_and_fails_closed(tmp_path: Path) -> None:
    layout = HostLayout(tmp_path / "host")
    for name in ("rel-1", "rel-2", "rel-3", "rel-4"):
        (layout.releases_dir / name / "source").mkdir(parents=True)
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-1")
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-2")
    (layout.deploy_staging_dir / "rel-old").mkdir(parents=True)
    (layout.backups_dir / "rel-1").mkdir(parents=True)
    (layout.backups_dir / "rel-2").mkdir(parents=True)
    (layout.backups_dir / "rel-3").mkdir(parents=True)

    # First call sees 100 MiB (too small), pruning brings it to 3000 MiB.
    calls = [0]

    def fake_disk_free(_path: Path) -> int:
        calls[0] += 1
        if (layout.releases_dir / "rel-3").exists():
            return 100 * 1024 * 1024
        return 3000 * 1024 * 1024

    ensure_disk_headroom(layout, min_free_mb=1024, keep_releases=1, disk_free_bytes=fake_disk_free)
    assert not (layout.releases_dir / "rel-3").exists()
    assert (layout.releases_dir / "rel-1").exists()
    assert (layout.releases_dir / "rel-2").exists()
    assert not (layout.deploy_staging_dir / "rel-old").exists()

    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        ensure_disk_headroom(
            layout,
            min_free_mb=1024,
            keep_releases=1,
            disk_free_bytes=lambda _p: 50 * 1024 * 1024,
        )


async def test_stream_bundle_via_filebody_and_verify_sha(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    membership = signed_membership(
        nodes=(
            NodeKey("air", public_key(KEYS["air"])),
            NodeKey("mini", public_key(KEYS["mini"])),
        )
    )
    trust = verify_document(membership)
    ctrl_home = tmp_path / "ctrl"
    ctrl_home.mkdir()
    key_file = ctrl_home / "node-key.hex"
    _ = key_file.write_text(KEYS["air"].private_bytes_raw().hex())
    key_file.chmod(0o600)
    token_file = ctrl_home / "cluster-token"
    token = "cluster-token-for-bundle-streaming-0123456789"  # noqa: S105
    _ = token_file.write_text(token)
    token_file.chmod(0o600)

    rel_id = f"rel-{_COMMIT[:10]}"
    # > 256 KiB payload so http_transport streams multiple 64 KiB chunks via FileBody.
    big_blob = b"meiva-bundle-chunk-" * 16_000
    tar_bytes = _make_tar_gz_bytes(
        {"services/agent_runner/agent_host/invocation/host_runtime/__init__.py": big_blob}
    )
    expected_sha = hashlib.sha256(tar_bytes).hexdigest()
    artifact = ctrl_home / "state" / "deploy-artifacts" / rel_id / "backend.tar.gz"
    artifact.parent.mkdir(parents=True)
    _ = artifact.write_bytes(tar_bytes)

    svc = PeerDeployService(
        host_home=ctrl_home,
        config_path=ctrl_home / "node.json",
        user_home=tmp_path,
        local_node="air",
        port=18281,
        uid=501,
        darwin=False,
        deploy_config=None,
        read_trust=lambda: trust,
        clock=lambda: now,
        mint_nonce=lambda: "ctrl-nonce-1",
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
                cluster=CLUSTER,
                target_node="air",
                action="bundle",
                release_id=rel_id,
                component="backend",
                source_node="mini",
                issued_at_ms=int(now.timestamp() * 1000),
                nonce="fetch-nonce-0001",
            )
            signed = sign_deploy_action(
                req, KEYS["mini"].sign, signer_kind="node", signer_node="mini"
            )
            dest = tmp_path / "downloaded" / "backend.tar.gz"
            await stream_bundle_to_disk(
                client,
                url,
                signed,
                dest,
                expected_sha256=expected_sha,
                expected_bytes=len(tar_bytes),
                bearer_token=token,
                peer_host="mini",
            )
            assert dest.read_bytes() == tar_bytes

            # Tampered expected sha fails closed and leaves no output file
            req2 = req.model_copy(update={"nonce": "fetch-nonce-0002"})
            signed2 = sign_deploy_action(
                req2, KEYS["mini"].sign, signer_kind="node", signer_node="mini"
            )
            bad_dest = tmp_path / "downloaded" / "bad.tar.gz"
            with pytest.raises(ValueError, match="sha256 mismatch"):
                await stream_bundle_to_disk(
                    client,
                    url,
                    signed2,
                    bad_dest,
                    expected_sha256="0" * 64,
                    expected_bytes=len(tar_bytes),
                    bearer_token=token,
                    peer_host="mini",
                )
            assert not bad_dest.exists()
    finally:
        server.close()
        await server.wait_closed()


def _make_sample_bundles_and_announcement(
    now: datetime,
    *,
    rel_id: str,
    source_node: str,
    nonce: str,
    package_json: bytes,
) -> tuple[bytes, bytes, ReleaseAnnouncement]:
    backend_tar = _make_tar_gz_bytes(
        {
            "services/agent_runner/agent_host/invocation/host_runtime/__init__.py": b"",
            "pyproject.toml": b"[project]\nname='meiva'\n",
        }
    )
    web_tar = _make_tar_gz_bytes(
        {
            "ui/web/package.json": package_json,
            "ui/web/src/app/page.tsx": b"export default function Page() { return null; }\n",
        }
    )
    ann = ReleaseAnnouncement(
        cluster=CLUSTER,
        release_id=rel_id,
        commit_sha=_COMMIT,
        backend_tar_sha256=hashlib.sha256(backend_tar).hexdigest(),
        backend_tar_bytes=len(backend_tar),
        web_tar_sha256=hashlib.sha256(web_tar).hexdigest(),
        web_tar_bytes=len(web_tar),
        components=("backend", "web"),
        source_node=source_node,
        issued_at_ms=int(now.timestamp() * 1000),
        expires_at_ms=int(now.timestamp() * 1000) + 60_000,
        nonce=nonce,
    )
    return backend_tar, web_tar, ann


def _pick(
    commands: list[tuple[list[str], dict[str, str] | None, Path | None]], tool: str, verb: str
) -> tuple[list[str], dict[str, str] | None, Path | None]:
    return next(c for c in commands if c[0][0].endswith(tool) and verb in c[0])


def _assert_staged_commands(
    commands: list[tuple[list[str], dict[str, str] | None, Path | None]],
    layout: HostLayout,
    rel_id: str,
    uv_cache: Path,
    pnpm_store: Path,
) -> None:
    # Backend and web legs run concurrently, so command order across legs is not fixed.
    uv_cmd, uv_env, uv_cwd = _pick(commands, "/uv", "sync")
    assert "--frozen" in uv_cmd
    assert "--no-dev" in uv_cmd
    assert uv_env is not None
    assert uv_env["UV_CACHE_DIR"] == str(uv_cache)
    assert uv_cwd == layout.releases_dir / rel_id / "source"
    pnpm_install_cmd, _, pnpm_install_cwd = _pick(commands, "/pnpm", "install")
    assert "--store-dir" in pnpm_install_cmd
    assert str(pnpm_store) in pnpm_install_cmd
    assert pnpm_install_cwd == layout.web_releases_dir / rel_id
    _, _, pnpm_build_cwd = _pick(commands, "/pnpm", "build")
    assert pnpm_build_cwd == layout.web_releases_dir / rel_id
    pnpm_verbs = [c[0][3] for c in commands if c[0][0].endswith("/pnpm")]
    assert pnpm_verbs == ["install", "build"]


async def test_prepare_peer_release_stages_backend_and_web(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    host_home = tmp_path / "host"
    user_home = tmp_path / "user"
    host_home.mkdir()
    user_home.mkdir()
    cfg_path = host_home / "node.json"
    _ = cfg_path.write_text('{"node":"mini"}', encoding="utf-8")
    layout = HostLayout(host_home)

    rel_id = f"rel-{_COMMIT[:10]}"
    backend_tar, web_tar, ann = _make_sample_bundles_and_announcement(
        now,
        rel_id=rel_id,
        source_node="air",
        nonce="prep-nonce-0001",
        package_json=b'{"name":"meiva-frontend"}\n',
    )

    commands: list[tuple[list[str], dict[str, str] | None, Path | None]] = []

    def fake_run(
        args: Sequence[str], env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        commands.append((list(args), env, cwd))
        if args[0] == "/opt/homebrew/bin/uv":
            src_dir = Path(args[2])
            py = src_dir / ".venv" / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            _ = py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            py.chmod(0o755)
        elif args[0] == "/opt/homebrew/bin/pnpm" and "build" in args:
            web_dir = Path(args[2])
            (web_dir / ".next").mkdir(parents=True, exist_ok=True)
            _ = (web_dir / ".next" / "BUILD_ID").write_text("next-build-1\n", encoding="utf-8")
            next_bin = web_dir / "node_modules" / "next" / "dist" / "bin" / "next"
            next_bin.parent.mkdir(parents=True, exist_ok=True)
            _ = next_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        return 0, ""

    uv_cache = tmp_path / "uv-cache"
    pnpm_store = tmp_path / "pnpm-store"
    deploy_cfg = LocalDeployConfig(
        python_bin=Path("/opt/homebrew/bin/python3.12"),
        uv_bin=Path("/opt/homebrew/bin/uv"),
        node_bin=Path("/opt/homebrew/bin/node"),
        pnpm_bin=Path("/opt/homebrew/bin/pnpm"),
        host_label="io.meiva.host.mini",
        web_label="io.meiva.web.mini",
        uv_cache_dir=uv_cache,
        pnpm_store_path=pnpm_store,
    )

    async def fake_fetch(component: str, dest: Path) -> None:
        _ = dest.write_bytes(backend_tar if component == "backend" else web_tar)

    res = await prepare_peer_release(
        layout=layout,
        config_path=cfg_path,
        user_home=user_home,
        deploy_cfg=deploy_cfg,
        announcement=ann,
        fetch_bundle=fake_fetch,
        clock=lambda: now,
        run_subprocess=fake_run,
        disk_free_bytes=lambda _p: 10 * 1024 * 1024 * 1024,
    )
    assert res.status == "staged"
    assert (layout.releases_dir / rel_id / "source" / RELEASE_RECORD).is_file()
    assert (layout.releases_dir / rel_id / ".venv" / "bin" / "python").exists()
    assert (layout.web_releases_dir / rel_id / ".next" / "BUILD_ID").is_file()
    assert not (layout.deploy_staging_dir / rel_id).exists()
    status_doc = TypeAdapter(dict[str, object]).validate_json(
        (layout.deploy_runs_dir / f"{rel_id}.json").read_bytes()
    )
    assert status_doc["status"] == "staged"
    assert status_doc["commit_sha"] == _COMMIT
    stage_names = {s["name"] for s in _stage_records(status_doc)}
    assert {
        "disk_headroom",
        "bundle_fetch",
        "extract",
        "uv_sync",
        "preflight",
        "pnpm_install",
        "pnpm_build",
        "web_validate",
    } <= stage_names
    assert status_doc["web_unchanged"] is False
    timings = TypeAdapter(dict[str, float]).validate_python(status_doc["timings"])
    assert "uv_sync_s" in timings and "pnpm_build_s" in timings
    events = (layout.deploy_runs_dir / f"{rel_id}.events.jsonl").read_text().splitlines()
    assert any('"event": "stage_end"' in line and '"name": "uv_sync"' in line for line in events)

    _assert_staged_commands(commands, layout, rel_id, uv_cache, pnpm_store)


async def test_prepare_peer_release_sets_cwd_for_corepack_pnpm_real_subprocess(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    host_home = tmp_path / "host"
    user_home = tmp_path / "user"
    tools_dir = tmp_path / "tools"
    for directory in (host_home, user_home, tools_dir):
        directory.mkdir()
    cfg_path = host_home / "node.json"
    _ = cfg_path.write_text('{"node":"company-air"}', encoding="utf-8")
    layout = HostLayout(host_home)

    fake_uv = tools_dir / "uv"
    _ = fake_uv.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'test -f "pyproject.toml"\n'
        'mkdir -p ".venv/bin"\n'
        'cat > ".venv/bin/python" << "EOF"\n'
        "#!/bin/sh\nexit 0\nEOF\n"
        'chmod +x ".venv/bin/python"\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    fake_node = tools_dir / "node"
    _ = fake_node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_node.chmod(0o755)

    # Simulate corepack: inspects cwd (not --dir) for packageManager "pnpm@11.9.0".
    fake_pnpm = tools_dir / "pnpm"
    _ = fake_pnpm.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ ! -f "package.json" ] || ! grep -q \'"packageManager":"pnpm@11.9.0"\' "package.json"; then\n'
        '  echo "ERROR: Your current pnpm is v11.5.0" >&2\n'
        "  exit 1\n"
        "fi\n"
        'if [ "${3:-}" = "build" ]; then\n'
        '  mkdir -p ".next" "node_modules/next/dist/bin"\n'
        '  echo "corepack-ok" > ".next/BUILD_ID"\n'
        '  echo "#!/bin/sh" > "node_modules/next/dist/bin/next"\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_pnpm.chmod(0o755)

    rel_id = f"rel-{_COMMIT[:10]}"
    backend_tar, web_tar, ann = _make_sample_bundles_and_announcement(
        now,
        rel_id=rel_id,
        source_node="macmini",
        nonce="prep-corepack-0001",
        package_json=b'{"name":"meiva-frontend","packageManager":"pnpm@11.9.0"}\n',
    )
    deploy_cfg = LocalDeployConfig(
        python_bin=Path("/opt/homebrew/bin/python3.12"),
        uv_bin=fake_uv,
        node_bin=fake_node,
        pnpm_bin=fake_pnpm,
        host_label="io.meiva.host.company-air",
        web_label="io.meiva.web.company-air",
    )

    async def fake_fetch(component: str, dest: Path) -> None:
        _ = dest.write_bytes(backend_tar if component == "backend" else web_tar)

    res = await prepare_peer_release(
        layout=layout,
        config_path=cfg_path,
        user_home=user_home,
        deploy_cfg=deploy_cfg,
        announcement=ann,
        fetch_bundle=fake_fetch,
        clock=lambda: now,
        disk_free_bytes=lambda _p: 10 * 1024 * 1024 * 1024,
    )
    assert res.status == "staged"
    assert (layout.web_releases_dir / rel_id / ".next" / "BUILD_ID").read_text(
        encoding="utf-8"
    ).strip() == "corepack-ok"
