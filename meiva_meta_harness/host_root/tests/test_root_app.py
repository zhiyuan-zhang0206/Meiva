from __future__ import annotations

import asyncio
import plistlib
import threading
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.root import (
    ROOT_ACTIVATE_PATH,
    ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STATUS_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootLifecycleReply,
    RootStageReply,
    RootStatusReply,
)
from base.host.boundary.untyped import object_of
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host.system.process_supervisor import ServiceRef, ServiceState
from meiva_meta_harness.host_root.app import build_app, build_server
from meiva_meta_harness.host_root.bridges import bridge_release_python

from .root_fixture import (
    BRIDGE_LABEL,
    HOST_LABEL,
    NEW_SHA,
    OLD_SHA,
    SIDE_LABEL,
    UID,
    WEB_LABEL,
    RootHarness,
    auth_headers,
    make_release_archive,
    make_symlink_escape_archive,
    no_exit,
    write_token,
)


@pytest.mark.asyncio
async def test_auth_fails_closed_and_tracks_token_rotation(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=OLD_SHA,
        request_exit=no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for method, path in (
            ("GET", ROOT_STATUS_PATH),
            ("POST", ROOT_STOP_PATH),
            ("POST", ROOT_START_PATH),
            ("POST", ROOT_STAGE_PATH),
            ("POST", ROOT_ACTIVATE_PATH),
        ):
            res = await client.request(method, path)
            assert res.status_code == 401
            bad = await client.request(method, path, headers=auth_headers("wrong-token"))
            assert bad.status_code == 401

        ok = await client.get(ROOT_STATUS_PATH, headers=auth_headers())
        assert ok.status_code == 200

        # World-readable token fails closed with 503.
        (harness.host_home / "meiva.token").chmod(0o644)
        assert (await client.get(ROOT_STATUS_PATH, headers=auth_headers())).status_code == 503

        # Missing token fails closed with 503.
        (harness.host_home / "meiva.token").unlink()
        assert (await client.get(ROOT_STATUS_PATH, headers=auth_headers())).status_code == 503

        # Rotation takes effect immediately without rebuilding the app.
        rotated = "rotated-token-0123456789"
        _ = write_token(harness.host_home, token=rotated)
        assert (await client.get(ROOT_STATUS_PATH, headers=auth_headers())).status_code == 401
        assert (await client.get(ROOT_STATUS_PATH, headers=auth_headers(rotated))).status_code == (
            200
        )


async def _assert_initial_running_status(client: httpx.AsyncClient) -> None:
    st = RootStatusReply.model_validate_json(
        (await client.get(ROOT_STATUS_PATH, headers=auth_headers())).content
    )
    assert st.root_pid == 777
    assert st.root_sha == OLD_SHA
    assert st.current_release == "rel-old"
    assert st.host_healthy is True
    assert st.web_healthy is True
    assert len(st.services) == 3
    assert len(st.bridges) == 1


async def _assert_stop_phase(client: httpx.AsyncClient, harness: RootHarness) -> None:
    stop_res = await client.post(ROOT_STOP_PATH, headers=auth_headers(), content=b"{}")
    assert stop_res.status_code == 200
    stop_reply = RootLifecycleReply.model_validate_json(stop_res.content)
    assert stop_reply.ok is True
    assert stop_reply.action == "stop"
    assert stop_reply.stopped_or_started == (BRIDGE_LABEL, WEB_LABEL, SIDE_LABEL, HOST_LABEL)
    assert len(harness.quiesce_calls) == 1
    st_stopped = RootStatusReply.model_validate_json(
        (await client.get(ROOT_STATUS_PATH, headers=auth_headers())).content
    )
    assert st_stopped.host_healthy is False
    assert st_stopped.web_healthy is False
    assert all(not svc.running for svc in (*st_stopped.services, *st_stopped.bridges))


async def _assert_stage_while_stopped(client: httpx.AsyncClient, harness: RootHarness) -> None:
    archive = make_release_archive(NEW_SHA, wrapper="meiva-release")
    stage_res = await client.post(
        ROOT_STAGE_PATH,
        headers={
            **auth_headers(),
            ROOT_RELEASE_ID_HEADER: "rel-new",
            ROOT_RELEASE_SHA_HEADER: NEW_SHA,
        },
        content=archive,
    )
    assert stage_res.status_code == 200
    stage_reply = RootStageReply.model_validate_json(stage_res.content)
    assert stage_reply.ok is True
    assert stage_reply.staged_bridges == (BRIDGE_LABEL,)
    assert harness.events == [
        f"stage:harness:{NEW_SHA}",
        "stage:web_pools",
        "stage:host:rel-new",
        "stage:bridges:rel-new",
    ]
    assert not (harness.layout.deploy_staging_dir / "root-stage-rel-new").exists()


async def _assert_activate_while_stopped(client: httpx.AsyncClient, harness: RootHarness) -> None:
    act_res = await client.post(
        ROOT_ACTIVATE_PATH,
        headers=auth_headers(),
        content='{"release_id":"rel-new","include_bridges":true,"force":false}',
    )
    assert act_res.status_code == 200
    act_reply = RootActivateReply.model_validate_json(act_res.content)
    assert act_reply.ok is True
    assert act_reply.current_release == "rel-new"
    assert act_reply.previous_release == "rel-old"
    assert act_reply.restarted_services == ("host", "web", "pty-sessions")
    assert act_reply.restarted_bridges == (BRIDGE_LABEL,)
    assert (harness_root(harness.meiva_home) / "current").resolve().name == NEW_SHA
    assert harness.bridge_plist is not None
    assert plistlib.loads(harness.bridge_plist.read_bytes())["ProgramArguments"][0] == str(
        bridge_release_python(harness.meiva_home, "rel-new")
    )


async def _assert_stop_without_bridges_and_start(
    client: httpx.AsyncClient, harness: RootHarness
) -> None:
    stop_no_bridge = RootLifecycleReply.model_validate_json(
        (
            await client.post(
                ROOT_STOP_PATH,
                headers=auth_headers(),
                content='{"include_bridges":false,"drain_timeout_s":0}',
            )
        ).content
    )
    assert stop_no_bridge.ok is True
    assert BRIDGE_LABEL not in stop_no_bridge.stopped_or_started
    assert harness.supervisor.current(ServiceRef(BRIDGE_LABEL, UID)).state is ServiceState.RUNNING
    start_reply = RootLifecycleReply.model_validate_json(
        (await client.post(ROOT_START_PATH, headers=auth_headers(), content=b"{}")).content
    )
    assert start_reply.ok is True
    assert start_reply.stopped_or_started == (HOST_LABEL, SIDE_LABEL, WEB_LABEL, BRIDGE_LABEL)


@pytest.mark.asyncio
async def test_full_maintenance_lifecycle_stop_stage_activate_start(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=OLD_SHA,
        request_exit=no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await _assert_initial_running_status(client)
        await _assert_stop_phase(client, harness)
        await _assert_stage_while_stopped(client, harness)
        await _assert_activate_while_stopped(client, harness)
        await _assert_stop_without_bridges_and_start(client, harness)


@pytest.mark.asyncio
async def test_concurrent_lock_returns_409_while_status_stays_open(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    harness.stage_entered = threading.Event()
    harness.stage_block = threading.Event()
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=OLD_SHA,
        request_exit=no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    archive = make_release_archive(NEW_SHA)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = asyncio.create_task(
            client.post(
                ROOT_STAGE_PATH,
                headers={
                    **auth_headers(),
                    ROOT_RELEASE_ID_HEADER: "rel-new",
                    ROOT_RELEASE_SHA_HEADER: NEW_SHA,
                },
                content=archive,
            )
        )
        while not harness.stage_entered.is_set():
            await asyncio.sleep(0.01)

        # Read-only status still succeeds while mutating op holds lock.
        assert (await client.get(ROOT_STATUS_PATH, headers=auth_headers())).status_code == 200
        conflict = await client.post(ROOT_STOP_PATH, headers=auth_headers(), content=b"{}")
        assert conflict.status_code == 409

        harness.stage_block.set()
        res = await first
        assert res.status_code == 200


@pytest.mark.asyncio
async def test_stage_rejects_traversal_symlink_mismatch_and_oversize(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=OLD_SHA,
        request_exit=no_exit,
        max_archive_bytes=4096,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for bad_archive in (
            make_release_archive(NEW_SHA, traversal=True),
            make_symlink_escape_archive(),
            make_release_archive(OLD_SHA),  # SHA mismatch vs header
        ):
            res = await client.post(
                ROOT_STAGE_PATH,
                headers={
                    **auth_headers(),
                    ROOT_RELEASE_ID_HEADER: "rel-bad",
                    ROOT_RELEASE_SHA_HEADER: NEW_SHA,
                },
                content=bad_archive,
            )
            assert res.status_code == 400
            reply = RootStageReply.model_validate_json(res.content)
            assert reply.ok is False
            assert not (harness.layout.deploy_staging_dir / "root-stage-rel-bad").exists()

        oversize = await client.post(
            ROOT_STAGE_PATH,
            headers={
                **auth_headers(),
                ROOT_RELEASE_ID_HEADER: "rel-big",
                ROOT_RELEASE_SHA_HEADER: NEW_SHA,
            },
            content=b"x" * 5000,
        )
        assert oversize.status_code == 413
        missing_hdr = await client.post(
            ROOT_STAGE_PATH,
            headers=auth_headers(),
            content=make_release_archive(NEW_SHA),
        )
        assert missing_hdr.status_code == 400


@pytest.mark.asyncio
async def test_a_failed_host_leaves_the_bridges_as_they_were(tmp_path: Path) -> None:
    harness = RootHarness(tmp_path)
    rel_dir = harness.layout.releases_dir / "rel-new"
    rel_dir.mkdir(parents=True)
    _ = (rel_dir / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=NEW_SHA, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=OLD_SHA,
        request_exit=no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        py = bridge_release_python(harness.meiva_home, "rel-new")
        py.parent.mkdir(parents=True, exist_ok=True)
        _ = py.write_text("#!/bin/sh\n", encoding="utf-8")
        harness.activate_ok = False
        res2 = await client.post(
            ROOT_ACTIVATE_PATH,
            headers=auth_headers(),
            content='{"release_id":"rel-new","include_bridges":true}',
        )
        assert res2.status_code == 500
        assert harness.bridge_plist is not None
        assert (
            plistlib.loads(harness.bridge_plist.read_bytes())["ProgramArguments"][0]
            == "/old/bridge/bin/interpreter"
        )


@pytest.mark.parametrize(
    ("root_sha", "activate_ok", "exits"),
    [(OLD_SHA, True, True), (NEW_SHA, True, False), (OLD_SHA, False, False)],
)
async def test_server_exits_after_answering_an_activation_of_another_commit(
    tmp_path: Path, root_sha: str, activate_ok: bool, exits: bool
) -> None:
    harness = RootHarness(tmp_path, with_bridge=False)
    harness.activate_ok = activate_ok
    release = harness.layout.releases_dir / "rel-new"
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=NEW_SHA, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )
    (harness_root(harness.meiva_home) / "releases" / NEW_SHA).mkdir()
    server = build_server(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=root_sha,
        bind_host="127.0.0.1",
        port=0,
    )
    # Off the main thread uvicorn leaves this process's signal handlers alone.
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
        address = TypeAdapter(tuple[object, ...]).validate_python(
            object_of(server.servers[0].sockets[0].getsockname)
        )
        assert len(address) >= 2 and isinstance(address[1], int)
        port = address[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10
        ) as client:
            res = await client.post(
                ROOT_ACTIVATE_PATH,
                headers=auth_headers(),
                content='{"release_id":"rel-new","include_bridges":false}',
            )
            assert RootActivateReply.model_validate_json(res.content).ok is activate_ok
            if exits:
                await asyncio.to_thread(thread.join, 10)
                assert not thread.is_alive()
            else:
                status = await client.get(ROOT_STATUS_PATH, headers=auth_headers())
                assert status.status_code == 200
                assert not server.should_exit
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)
