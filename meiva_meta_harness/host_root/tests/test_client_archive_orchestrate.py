from __future__ import annotations

import json
import subprocess
import tarfile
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
    RootActivateRequest,
    RootErrorReply,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootServiceState,
    RootStageReply,
    RootStatusReply,
)
from base.native_process.loaded_commit import RELEASE_RECORD, read_release_record
from meiva_meta_harness.host_root.archive import (
    ReleaseArchive,
    build_release_archive,
    resolve_release_ref,
)
from meiva_meta_harness.host_root.client import (
    RootClientError,
    RootControlClient,
    RootUnreachableError,
)
from meiva_meta_harness.host_root.orchestrate import (
    fleet_activate,
    fleet_start,
    fleet_status,
    fleet_stop,
    fleet_update,
)
from meiva_meta_harness.host_root.staging import extract_release_archive
from meiva_meta_harness.host_root.targets import (
    RootTarget,
    parse_host_selector,
    resolve_fleet_root_targets,
    resolve_local_root_target,
)

_TEST_TOKEN = "tok-123"  # noqa: S105
_JSON_DICT = TypeAdapter(dict[str, object])


def _write_host_json(
    host_home: Path, payload: dict[str, object], *, token: str = _TEST_TOKEN
) -> None:
    host_home.mkdir(parents=True, exist_ok=True)
    _ = (host_home / "host.json").write_text(json.dumps(payload), encoding="utf-8")
    token_path = host_home / "meiva.token"
    _ = token_path.write_text(f"{token}\n", encoding="utf-8")
    token_path.chmod(0o600)


def _base_host_doc(tmp_path: Path, **overrides: object) -> dict[str, object]:
    doc: dict[str, object] = {
        "node": "mini",
        "cluster": "home",
        "port": 18281,
        "deploy": {
            "python_bin": "/opt/toolchain/bin/python3.12",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": "meiva.host.mini",
            "root_port": 18283,
            "host": {"browser_session_db": str(tmp_path / "sessions.sqlite3")},
        },
    }
    doc.update(overrides)
    return doc


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.name", "Meiva Test"],
        ["git", "config", "user.email", "test@meiva.invalid"],
    ):
        _ = subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True)  # noqa: S603
    _ = (repo / "pyproject.toml").write_text("[project]\nname = 'meiva'\n", encoding="utf-8")
    script = repo / "run.sh"
    _ = script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o755)
    _ = (repo / "link").symlink_to("pyproject.toml")
    _ = subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    _ = subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=repo, check=True, capture_output=True
    )
    _ = subprocess.run(["git", "tag", "v1"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _status_reply(
    node: str, *, host_healthy: bool = True, web_healthy: bool = True
) -> dict[str, object]:
    return RootStatusReply(
        node=node,
        root_pid=100,
        root_sha="a" * 40,
        current_release="rel-old",
        previous_release=None,
        host_healthy=host_healthy,
        web_healthy=web_healthy,
        services=(
            RootServiceState(
                name="host",
                label=f"meiva.host.{node}",
                running=host_healthy,
                pid=10 if host_healthy else None,
            ),
            RootServiceState(
                name="web",
                label=f"meiva.web.{node}",
                running=web_healthy,
                pid=11 if web_healthy else None,
            ),
        ),
        bridges=(),
    ).model_dump(mode="json")


def _targets() -> tuple[RootTarget, RootTarget, RootTarget]:
    return (
        RootTarget(
            node="mini",
            base_url="http://127.0.0.1:18283",
            token=_TEST_TOKEN,
            root_port=18283,
            is_local=True,
        ),
        RootTarget(
            node="air",
            base_url="http://10.0.0.2:18283",
            token=_TEST_TOKEN,
            root_port=18283,
            is_local=False,
        ),
        RootTarget(
            node="studio",
            base_url="http://10.0.0.3:18283",
            token=_TEST_TOKEN,
            root_port=18283,
            is_local=False,
        ),
    )


def _dummy_archive(tmp_path: Path, sha: str = "a" * 40) -> ReleaseArchive:
    archive_path = tmp_path / "release.tar.gz"
    _ = archive_path.write_bytes(b"fake-gzip-payload-for-transport-tests")
    return ReleaseArchive(
        sha=sha,
        release_id=f"rel-{sha[:10]}",
        path=archive_path,
        code_version=42,
        committed_at="2026-12-21T09:00:00+00:00",
    )


def test_parse_host_selector_and_target_resolution(tmp_path: Path) -> None:
    assert parse_host_selector(None) is None
    assert parse_host_selector(["mini,air", "air", "studio"]) == ("mini", "air", "studio")
    with pytest.raises(ValueError, match="Invalid --hosts"):
        _ = parse_host_selector(["mini,"])
    with pytest.raises(ValueError, match="at least one host"):
        _ = parse_host_selector([])

    host_home = tmp_path / "host"
    user_home = tmp_path / "user"
    doc = _base_host_doc(
        tmp_path,
        peer={
            "host": "10.0.0.1",
            "port": 18282,
            "protected_peer_network": "10.0.0.0/8",
            "endpoints": {
                "air": "http://10.0.0.2:18282/ignored?x=1",
                "studio": "http://10.0.0.3:19999",
                "mini": "http://10.9.9.9:18282",
            },
        },
    )
    _write_host_json(host_home, doc, token=_TEST_TOKEN)

    local = resolve_local_root_target(host_home, user_home=user_home)
    assert local == RootTarget(
        node="mini",
        base_url="http://10.0.0.1:18283",
        token=_TEST_TOKEN,
        root_port=18283,
        is_local=True,
    )

    fleet = resolve_fleet_root_targets(host_home, user_home=user_home)
    assert [(t.node, t.base_url, t.is_local) for t in fleet] == [
        ("mini", "http://10.0.0.1:18283", True),
        ("air", "http://10.0.0.2:18283", False),
        ("studio", "http://10.0.0.3:18283", False),
    ]

    subset = resolve_fleet_root_targets(host_home, user_home=user_home, hosts=("studio", "mini"))
    assert [t.node for t in subset] == ["studio", "mini"]

    with pytest.raises(ValueError, match="Unknown host"):
        _ = resolve_fleet_root_targets(host_home, user_home=user_home, hosts=("mini", "ghost"))

    (host_home / "meiva.token").chmod(0o644)
    with pytest.raises(RuntimeError, match=r"meiva\.token"):
        _ = resolve_local_root_target(host_home, user_home=user_home)

    bad_endpoint = _base_host_doc(
        tmp_path,
        peer={"host": "127.0.0.1", "port": 18282, "endpoints": {"air": "ssh://10.0.0.2:22"}},
    )
    _write_host_json(host_home, bad_endpoint)
    with pytest.raises(ValueError, match=r"http\(s\) URL"):
        _ = resolve_fleet_root_targets(host_home, user_home=user_home)


def test_build_release_archive_deterministic_and_staging_compatible(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_git_repo(repo)
    out1 = tmp_path / "out" / "first.tar.gz"
    out2 = tmp_path / "out" / "second.tar.gz"

    arch1 = build_release_archive(repo, "v1", out1)
    arch2 = build_release_archive(repo, "HEAD", out2)

    assert arch1.sha == arch2.sha == sha
    assert arch1.release_id == f"rel-{sha[:10]}"
    assert arch1.code_version == 1
    assert out1.read_bytes() == out2.read_bytes()
    assert not list(out1.parent.glob("*.raw.tar"))
    assert not list(out1.parent.glob("*.tmp.gz"))

    with tarfile.open(out1, mode="r:gz") as tf:
        names = tf.getnames()
        assert RELEASE_RECORD in names
        assert "pyproject.toml" in names

    extracted = tmp_path / "extracted"
    source_root = extract_release_archive(out1, extracted)
    record = read_release_record(source_root)
    assert record is not None
    assert record.commit == sha
    assert record.code_version == 1
    assert (source_root / "link").is_symlink()

    with pytest.raises(RuntimeError, match="git command failed"):
        _ = build_release_archive(repo, "does-not-exist", tmp_path / "out" / "fail.tar.gz")
    assert not (tmp_path / "out" / "fail.tar.gz").exists()


def test_root_control_client_streaming_and_errors(tmp_path: Path) -> None:
    archive = _dummy_archive(tmp_path)
    target = _targets()[1]
    seen: list[tuple[str, str, dict[str, str], bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen.append((request.method, str(request.url), dict(request.headers), body))
        path = request.url.path
        if path == ROOT_STATUS_PATH:
            return httpx.Response(200, json=_status_reply("air"))
        if path == ROOT_STOP_PATH:
            return httpx.Response(
                200,
                json=RootLifecycleReply(
                    node="air", ok=True, action="stop", stopped_or_started=("meiva.host.air",)
                ).model_dump(mode="json"),
            )
        if path == ROOT_START_PATH:
            return httpx.Response(
                200,
                json=RootLifecycleReply(
                    node="air", ok=True, action="start", stopped_or_started=("meiva.host.air",)
                ).model_dump(mode="json"),
            )
        if path == ROOT_STAGE_PATH:
            assert request.headers[ROOT_RELEASE_SHA_HEADER] == archive.sha
            assert request.headers[ROOT_RELEASE_ID_HEADER] == archive.release_id
            assert request.headers["authorization"] == f"Bearer {_TEST_TOKEN}"
            assert request.url.params["include_bridges"] == "false"
            assert int(request.headers["content-length"]) == archive.path.stat().st_size
            return httpx.Response(
                200,
                json=RootStageReply(
                    node="air", ok=True, release_id=archive.release_id, sha=archive.sha
                ).model_dump(mode="json"),
            )
        if path == ROOT_ACTIVATE_PATH:
            payload = _JSON_DICT.validate_json(body)
            assert payload["release_id"] == archive.release_id
            return httpx.Response(
                200,
                json=RootActivateReply(
                    node="air",
                    ok=True,
                    release_id=archive.release_id,
                    current_release=archive.release_id,
                    previous_release="rel-old",
                    restarted_services=("host",),
                ).model_dump(mode="json"),
            )
        return httpx.Response(404, json=RootErrorReply(error="not found").model_dump(mode="json"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = RootControlClient(client=http)
        assert client.status(target).node == "air"
        assert client.stop(target, RootLifecycleRequest(drain_timeout_s=0.0)).ok
        assert client.start(target, RootLifecycleRequest()).ok
        assert client.stage(
            target,
            archive.path,
            release_sha=archive.sha,
            release_id=archive.release_id,
            include_bridges=False,
        ).ok
        assert client.activate(target, RootActivateRequest(release_id=archive.release_id)).ok

    def err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == ROOT_STATUS_PATH:
            return httpx.Response(
                401, json=RootErrorReply(error="unauthorized").model_dump(mode="json")
            )
        if request.url.path == ROOT_STAGE_PATH:
            return httpx.Response(
                400,
                json=RootStageReply(
                    node="air",
                    ok=False,
                    release_id=archive.release_id,
                    sha=archive.sha,
                    error="bad archive",
                ).model_dump(mode="json"),
            )
        raise httpx.ConnectError("connection refused", request=request)

    with httpx.Client(transport=httpx.MockTransport(err_handler)) as http:
        client = RootControlClient(client=http)
        with pytest.raises(RootClientError, match="unauthorized"):
            _ = client.status(target)
        with pytest.raises(RootClientError, match="bad archive"):
            _ = client.stage(
                target, archive.path, release_sha=archive.sha, release_id=archive.release_id
            )
        with pytest.raises(RootUnreachableError, match=r"meiva root install.*Aqua GUI session"):
            _ = client.start(target, RootLifecycleRequest())


def _stage_response(
    node: str, request: httpx.Request, stage_fail: set[str] | None
) -> httpx.Response:
    _ = request.read()
    if stage_fail and node in stage_fail:
        return httpx.Response(500, json=RootErrorReply(error="disk full").model_dump(mode="json"))
    return httpx.Response(
        200,
        json=RootStageReply(
            node=node,
            ok=True,
            release_id=request.headers[ROOT_RELEASE_ID_HEADER],
            sha=request.headers[ROOT_RELEASE_SHA_HEADER],
        ).model_dump(mode="json"),
    )


def _stop_response(node: str, stop_fail: set[str] | None) -> httpx.Response:
    if stop_fail and node in stop_fail:
        return httpx.Response(
            500,
            json=RootLifecycleReply(
                node=node, ok=False, action="stop", stopped_or_started=(), error="stuck"
            ).model_dump(mode="json"),
        )
    return httpx.Response(
        200,
        json=RootLifecycleReply(
            node=node, ok=True, action="stop", stopped_or_started=(f"meiva.host.{node}",)
        ).model_dump(mode="json"),
    )


def _activate_response(
    node: str, request: httpx.Request, activate_fail: set[str] | None
) -> httpx.Response:
    body = _JSON_DICT.validate_json(request.read())
    rel_id = str(body["release_id"])
    if activate_fail and node in activate_fail:
        return httpx.Response(
            500,
            json=RootActivateReply(
                node=node,
                ok=False,
                release_id=rel_id,
                current_release="rel-old",
                previous_release=None,
                error="probe failed",
            ).model_dump(mode="json"),
        )
    return httpx.Response(
        200,
        json=RootActivateReply(
            node=node,
            ok=True,
            release_id=rel_id,
            current_release=rel_id,
            previous_release="rel-old",
            restarted_services=("host",),
        ).model_dump(mode="json"),
    )


def _fake_fleet_transport(
    events: list[tuple[str, str]],
    *,
    stage_fail: set[str] | None = None,
    stop_fail: set[str] | None = None,
    activate_fail: set[str] | None = None,
    unhealthy: set[str] | None = None,
    unreachable: set[str] | None = None,
) -> httpx.MockTransport:
    host_by_host = {"127.0.0.1": "mini", "10.0.0.2": "air", "10.0.0.3": "studio"}

    def handler(request: httpx.Request) -> httpx.Response:
        node = host_by_host[request.url.host]
        path = request.url.path
        events.append((node, path))
        if unreachable and node in unreachable:
            raise httpx.ConnectError("refused", request=request)
        if path == ROOT_STATUS_PATH:
            return httpx.Response(
                200,
                json=_status_reply(node, host_healthy=not (unhealthy and node in unhealthy)),
            )
        if path == ROOT_STAGE_PATH:
            return _stage_response(node, request, stage_fail)
        if path == ROOT_STOP_PATH:
            return _stop_response(node, stop_fail)
        if path == ROOT_START_PATH:
            return httpx.Response(
                200,
                json=RootLifecycleReply(
                    node=node,
                    ok=True,
                    action="start",
                    stopped_or_started=(f"meiva.host.{node}",),
                ).model_dump(mode="json"),
            )
        if path == ROOT_ACTIVATE_PATH:
            return _activate_response(node, request, activate_fail)
        raise AssertionError(f"unexpected path {path}")

    return httpx.MockTransport(handler)


def test_fleet_status_stop_start_and_ordering() -> None:
    targets = _targets()
    events: list[tuple[str, str]] = []
    with httpx.Client(transport=_fake_fleet_transport(events, unhealthy={"air"})) as http:
        client = RootControlClient(client=http)
        st = fleet_status(targets, client)
        assert not st.ok
        assert [h.status for h in st.hosts] == ["healthy", "unhealthy", "healthy"]

    events.clear()
    with httpx.Client(transport=_fake_fleet_transport(events)) as http:
        client = RootControlClient(client=http)
        stopped = fleet_stop(targets, client, RootLifecycleRequest())
        assert stopped.ok
        stop_order = [n for n, p in events if p == ROOT_STOP_PATH]
        assert stop_order[-1] == "mini"
        assert set(stop_order[:2]) == {"air", "studio"}

        events.clear()
        started = fleet_start(targets, client, RootLifecycleRequest())
        assert started.ok
        assert len(events) == 3

    events.clear()
    with httpx.Client(transport=_fake_fleet_transport(events, stop_fail={"air"})) as http:
        client = RootControlClient(client=http)
        stopped = fleet_stop(targets, client, RootLifecycleRequest())
        assert not stopped.ok
        by_node = {h.node: h for h in stopped.hosts}
        assert by_node["air"].status == "failed"
        assert by_node["mini"].status == "skipped"


def test_a_reply_names_what_is_degraded_only_when_something_is() -> None:
    """A CLI of the release before the field refuses an unknown one; on a healthy host it reads
    every reply."""
    reply = RootLifecycleReply(node="mini", ok=True, action="start", stopped_or_started=())
    assert "degraded" not in _JSON_DICT.validate_json(reply.model_dump_json())
    down = reply.model_copy(update={"degraded": ("web: down",)})
    assert _JSON_DICT.validate_json(down.model_dump_json())["degraded"] == ["web: down"]


def test_a_host_whose_core_serves_is_ok_and_named_with_what_is_down(tmp_path: Path) -> None:
    targets = _targets()
    line = "browser: port in use"

    def reply(request: httpx.Request) -> httpx.Response:
        node = {"127.0.0.1": "mini", "10.0.0.2": "air"}.get(request.url.host, "studio")
        degraded = (line,) if node == "air" else ()
        path = request.url.path
        if path == ROOT_STATUS_PATH:
            body = _status_reply(node, web_healthy=node != "studio")
            if degraded:
                body["degraded"] = list(degraded)
        elif path == ROOT_STAGE_PATH:
            release = request.headers[ROOT_RELEASE_ID_HEADER]
            body = RootStageReply(node=node, ok=True, release_id=release, sha="a" * 40).model_dump(
                mode="json"
            )
        elif path == ROOT_ACTIVATE_PATH:
            body = RootActivateReply(
                node=node,
                ok=True,
                release_id="rel-aaaaaaaaaa",
                current_release="rel-aaaaaaaaaa",
                previous_release=None,
                restarted_services=("host",),
                degraded=degraded,
            ).model_dump(mode="json")
        else:
            body = RootLifecycleReply(
                node=node, ok=True, action="start", stopped_or_started=(), degraded=degraded
            ).model_dump(mode="json")
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        client = RootControlClient(client=http)
        status = fleet_status(targets, client)
        started = fleet_start(targets, client, RootLifecycleRequest())
        stopped = fleet_stop(targets, client, RootLifecycleRequest())
        updated = fleet_update(targets, client, archive=_dummy_archive(tmp_path))
    assert status.ok and started.ok and stopped.ok and updated.ok
    assert [host.status for host in status.hosts] == ["healthy", "degraded", "degraded"]
    assert status.summary == "1/3 host(s) healthy; degraded: air (1), studio (1)"
    assert status.hosts[2].degraded == ("web: it does not serve /login",)
    for result in (started, stopped, updated):
        by_node = {host.node: host for host in result.hosts}
        assert by_node["air"].status == "degraded" and by_node["air"].degraded == (line,)
        assert by_node["studio"].degraded == ()
        assert result.summary is not None and result.summary.endswith("; degraded: air (1)")


def test_fleet_update_aborts_on_stage_failure_and_supports_stage_only(tmp_path: Path) -> None:
    targets = _targets()
    archive = _dummy_archive(tmp_path)

    events: list[tuple[str, str]] = []
    with httpx.Client(transport=_fake_fleet_transport(events, stage_fail={"studio"})) as http:
        client = RootControlClient(client=http)
        res = fleet_update(targets, client, archive=archive)
        assert not res.ok
        assert res.aborted_before_activate is True
        assert all(p == ROOT_STAGE_PATH for _, p in events)

    events.clear()
    with httpx.Client(transport=_fake_fleet_transport(events)) as http:
        client = RootControlClient(client=http)
        res = fleet_update(targets, client, archive=archive, stage_only=True)
        assert res.ok
        assert all(p == ROOT_STAGE_PATH for _, p in events)


def test_fleet_update_skips_local_on_remote_failures(tmp_path: Path) -> None:
    targets = _targets()
    archive = _dummy_archive(tmp_path)

    events: list[tuple[str, str]] = []
    with httpx.Client(transport=_fake_fleet_transport(events, activate_fail={"air"})) as http:
        client = RootControlClient(client=http)
        res = fleet_update(targets, client, archive=archive)
        assert not res.ok
        by_node = {h.node: h for h in res.hosts}
        assert by_node["air"].status == "activate_failed"
        assert by_node["mini"].status == "skipped"
        assert ("mini", ROOT_ACTIVATE_PATH) not in events


def test_resolve_release_ref(tmp_path: Path) -> None:
    sha = "AbCdEf0123" + "4" * 30
    assert resolve_release_ref(sha) == ("rel-abcdef0123", sha.lower())
    assert resolve_release_ref("rel-ABCDEF0123") == ("rel-abcdef0123", None)
    for bad in ("", "main", "HEAD", sha[:10], "rel-123", "rel-../abcde", "REL-ABCDEF0123"):
        with pytest.raises(ValueError):
            _ = resolve_release_ref(bad)

    repo = tmp_path / "repo"
    repo_sha = _init_git_repo(repo)
    assert resolve_release_ref("v1", repo_path=repo) == (f"rel-{repo_sha[:10]}", repo_sha)


def test_fleet_activate_skips_stage_and_times_hosts() -> None:
    sha = "abcdef0123" + "4" * 30
    targets = _targets()
    events: list[tuple[str, str]] = []
    ticks = iter([10.0, 12.5, 20.0, 21.0, 30.0, 30.7])
    with httpx.Client(transport=_fake_fleet_transport(events)) as http:
        client = RootControlClient(client=http)
        res = fleet_activate(
            targets,
            client,
            release_id="rel-abcdef0123",
            sha=sha,
            monotonic=lambda: next(ticks),
        )
    assert res.ok
    assert res.release_id == "rel-abcdef0123"
    assert res.sha == sha
    assert res.aborted_before_activate is False
    assert all(p == ROOT_ACTIVATE_PATH for _, p in events)
    assert events[-1] == ("mini", ROOT_ACTIVATE_PATH)
    assert all(" in " in h.detail and h.detail.endswith("s") for h in res.hosts)


def test_fleet_activate_skips_local_on_remote_failure() -> None:
    targets = _targets()
    events: list[tuple[str, str]] = []
    with httpx.Client(transport=_fake_fleet_transport(events, activate_fail={"air"})) as http:
        client = RootControlClient(client=http)
        res = fleet_activate(targets, client, release_id="rel-abcdef0123")
    assert not res.ok
    assert res.sha is None
    assert all(p == ROOT_ACTIVATE_PATH for _, p in events)
    by_node = {h.node: h for h in res.hosts}
    assert by_node["air"].status == "activate_failed"
    assert by_node["mini"].status == "skipped"
    assert ("mini", ROOT_ACTIVATE_PATH) not in events
