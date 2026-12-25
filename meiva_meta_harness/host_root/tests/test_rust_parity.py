"""Cross-language `/root/v1/*` wire parity tests against the compiled Rust `meiva-host-root` binary."""

from __future__ import annotations

import io
import json
import shutil
import socket
import subprocess
import tarfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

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
    RootStageReply,
    RootStatusReply,
)
from base.host.system.launchd import render_unit_plist
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host_deploy import (
    HostLayout,
    atomic_symlink,
    read_deploy_status,
    read_last_stop,
    read_stage_timings,
)
from meiva_meta_harness.host_root.bridges import discover_bridges
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.targets import RootTarget

_CRATE_DIR = Path(__file__).resolve().parents[1] / "rust_supervisor"
_RELEASE_BIN = _CRATE_DIR / "target" / "release" / "meiva-host-root"
_SHA_A = "a" * 40
_SHA_B = "b" * 40
_REL_A = f"rel-{_SHA_A[:10]}"
_REL_B = f"rel-{_SHA_B[:10]}"
_TOKEN = "parity-test-bearer-token-0123456789"  # noqa: S105
_NODE = "demo"
_HOST_LABEL = "meiva.host.demo"
_WEB_LABEL = "meiva.web.demo"
_BRIDGE_LABEL = "meiva.bridge.sample"
_HEALTH_PATH = "/root/v1/health"
_ROLLBACK_PATH = "/root/v1/rollback"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        host_port: tuple[str, int] = sock.getsockname()
        return host_port[1]


def _ensure_release_binary() -> Path:
    if _RELEASE_BIN.is_file():
        return _RELEASE_BIN
    _ = subprocess.run(
        ["cargo", "build", "--release"],
        cwd=_CRATE_DIR,
        check=True,
        capture_output=True,
        text=True,
    )
    assert _RELEASE_BIN.is_file()
    return _RELEASE_BIN


def _write_archive(path: Path, sha: str, *, traversal: bool = False) -> Path:
    buf = io.BytesIO()
    record = (
        ReleaseRecord(commit=sha, code_version=1, committed_at="2026-12-25T08:00:00+00:00")
        .to_json()
        .encode("utf-8")
    )
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        if traversal:
            info = tarfile.TarInfo("../escape.txt")
            data = b"boom"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        else:
            for name, content in ((RELEASE_RECORD, record), ("pyproject.toml", b"[project]\n")):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
    _ = path.write_bytes(buf.getvalue())
    return path


def _write_plist(agents_dir: Path, label: str, args: list[str]) -> None:
    path = agents_dir / f"{label}.plist"
    raw = render_unit_plist(
        label=label,
        program_arguments=args,
        working_directory=agents_dir,
        stdout_path=agents_dir / f"{label}.out.log",
        stderr_path=agents_dir / f"{label}.err.log",
        environment={"HOME": str(agents_dir.parent)},
        lifecycle={"KeepAlive": True, "RunAtLoad": True},
    )
    _ = path.write_bytes(raw)
    path.chmod(0o600)


def _setup_temp_home(tmp_path: Path) -> tuple[Path, Path, Path, Path, HostLayout]:
    user_home = (tmp_path / "user").resolve()
    host_home = (tmp_path / "host").resolve()
    meiva_home = user_home / ".meiva"
    agents_dir = user_home / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True)
    host_home.mkdir(parents=True)
    meiva_home.mkdir(parents=True)

    token_file = host_home / "meiva.token"
    _ = token_file.write_text(_TOKEN + "\n", encoding="utf-8")
    token_file.chmod(0o600)

    host_json: dict[str, object] = {
        "node": _NODE,
        "cluster": "test",
        "port": 18281,
        "deploy": {
            "python_bin": "/opt/toolchain/bin/python3.12",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": _HOST_LABEL,
            "web_label": _WEB_LABEL,
            "browser_port": 8280,
            "web_port": 8290,
            "root_port": 18283,
            "min_free_mb": 128,
            "host": {"browser_session_db": str(host_home / "state" / "sessions.sqlite3")},
        },
    }
    _ = (host_home / "host.json").write_text(json.dumps(host_json), encoding="utf-8")

    layout = HostLayout(host_home)
    rel_a = layout.releases_dir / _REL_A
    rel_a.mkdir(parents=True)
    _ = (rel_a / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=_SHA_A, code_version=1, committed_at="2026-12-25T08:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )
    atomic_symlink(layout.current_link, rel_a)

    _write_plist(
        agents_dir,
        _HOST_LABEL,
        [
            "/opt/toolchain/bin/interpreter",
            str(host_home / "bin" / "node_entry.py"),
            "--home",
            str(host_home),
        ],
    )
    _write_plist(
        agents_dir,
        _WEB_LABEL,
        [
            "/opt/toolchain/bin/interpreter",
            str(host_home / "bin" / "web_entry.py"),
            "--home",
            str(host_home),
            "--port",
            "8290",
        ],
    )
    _write_plist(agents_dir, _BRIDGE_LABEL, ["/old/bridge/bin/interpreter", "--unit", "1"])
    return user_home, host_home, meiva_home, agents_dir, layout


@contextmanager
def _run_daemon(
    binary: Path,
    *,
    user_home: Path,
    host_home: Path,
    agents_dir: Path,
    port: int,
) -> Generator[str]:
    proc = subprocess.Popen(  # noqa: S603
        [
            str(binary),
            "--host-home",
            str(host_home),
            "--user-home",
            str(user_home),
            "--agents-dir",
            str(agents_dir),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--supervisor",
            "fake",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(100):
            if proc.poll() is not None:
                break
            try:
                resp = httpx.get(
                    f"{base_url}{_HEALTH_PATH}",
                    headers={"Authorization": f"Bearer {_TOKEN}"},
                    timeout=0.5,
                    trust_env=False,
                )
                if resp.status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                time.sleep(0.05)  # timing-guard: waits for daemon socket bind during fixture setup
        if not ready:
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            raise RuntimeError(
                f"meiva-host-root failed to become ready (rc={proc.poll()}): {stderr}"
            )
        yield base_url
    finally:
        proc.terminate()
        try:
            _ = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            _ = proc.wait(timeout=5)


def _assert_auth_and_schema(http: httpx.Client, base_url: str, auth: dict[str, str]) -> None:
    unauth = http.get(f"{base_url}{ROOT_STATUS_PATH}")
    assert unauth.status_code == 401
    assert RootErrorReply.model_validate_json(unauth.content).error == "unauthorized"

    bad_tok = http.get(f"{base_url}{ROOT_STATUS_PATH}", headers={"Authorization": "Bearer wrong"})
    assert bad_tok.status_code == 401
    _ = RootErrorReply.model_validate_json(bad_tok.content)

    extra = http.post(f"{base_url}{ROOT_STOP_PATH}", headers=auth, json={"unknown": True})
    assert extra.status_code == 400
    _ = RootErrorReply.model_validate_json(extra.content)

    bad_rel = http.post(
        f"{base_url}{ROOT_ACTIVATE_PATH}", headers=auth, json={"release_id": "rel..bad"}
    )
    assert bad_rel.status_code == 400
    _ = RootErrorReply.model_validate_json(bad_rel.content)


def _assert_status(
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
) -> None:
    raw_status = http.get(f"{base_url}{ROOT_STATUS_PATH}", headers=auth)
    assert raw_status.status_code == 200
    assert "degraded" not in raw_status.json()
    parsed_status = RootStatusReply.model_validate_json(raw_status.content)
    assert parsed_status.current_release == _REL_A
    assert parsed_status.previous_release is None
    assert parsed_status.host_healthy
    assert parsed_status.web_healthy
    assert client.status(target) == parsed_status


def _assert_stop_and_start(
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
    layout: HostLayout,
) -> None:
    raw_stop = http.post(f"{base_url}{ROOT_STOP_PATH}", headers=auth, json={})
    assert raw_stop.status_code == 200
    assert "degraded" not in raw_stop.json()
    stop_reply = RootLifecycleReply.model_validate_json(raw_stop.content)
    assert stop_reply.ok
    assert stop_reply.action == "stop"
    last_stop = read_last_stop(layout)
    assert last_stop is not None
    assert last_stop.previous_release == _REL_A
    assert last_stop.quiesce_drained is True

    _assert_start_idempotent(http, client, target, base_url, auth, layout)


def _assert_start_idempotent(
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
    layout: HostLayout,
) -> None:
    raw_start = http.post(
        f"{base_url}{ROOT_START_PATH}",
        headers=auth,
        json=RootLifecycleRequest().model_dump(mode="json"),
    )
    assert raw_start.status_code == 200
    start_reply = RootLifecycleReply.model_validate_json(raw_start.content)
    assert start_reply.ok
    assert start_reply.action == "start"
    assert not layout.last_stop_path.exists()
    assert layout.last_start_path.is_file()
    assert client.start(target, RootLifecycleRequest()).ok


def _assert_stage_parity(
    tmp_path: Path,
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
    layout: HostLayout,
) -> None:
    evil_archive = _write_archive(tmp_path / "evil.tar.gz", _SHA_B, traversal=True)
    evil_resp = http.post(
        f"{base_url}{ROOT_STAGE_PATH}",
        headers={
            **auth,
            ROOT_RELEASE_ID_HEADER: _REL_B,
            ROOT_RELEASE_SHA_HEADER: _SHA_B,
        },
        content=evil_archive.read_bytes(),
    )
    assert evil_resp.status_code == 400
    assert not RootStageReply.model_validate_json(evil_resp.content).ok

    good_archive = _write_archive(tmp_path / "good.tar.gz", _SHA_B)
    stage_reply = client.stage(target, good_archive, release_sha=_SHA_B, release_id=_REL_B)
    assert stage_reply.ok
    assert stage_reply.release_id == _REL_B
    assert stage_reply.staged_bridges == (_BRIDGE_LABEL,)
    stage_timings = read_stage_timings(layout.deploy_runs_dir / f"{_REL_B}.json")
    assert stage_timings is not None
    assert "extract_s" in stage_timings


def _assert_activate_parity(
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
    meiva_home: Path,
    agents_dir: Path,
    layout: HostLayout,
) -> None:
    miss = http.post(
        f"{base_url}{ROOT_ACTIVATE_PATH}", headers=auth, json={"release_id": "rel-missing"}
    )
    assert miss.status_code == 500
    assert not RootActivateReply.model_validate_json(miss.content).ok

    bridge_py = meiva_home / "bridge" / "releases" / _REL_B / ".venv" / "bin" / "python"
    bridge_py.parent.mkdir(parents=True, exist_ok=True)
    _ = bridge_py.write_text("#!/bin/sh\n", encoding="utf-8")
    bridge_py.chmod(0o755)

    act_reply = client.activate(target, RootActivateRequest(release_id=_REL_B))
    assert act_reply.ok
    assert act_reply.current_release == _REL_B
    assert act_reply.previous_release == _REL_A
    assert act_reply.restarted_bridges == (_BRIDGE_LABEL,)
    discovered = discover_bridges(agents_dir)
    assert discovered.units[0].program_arguments[0] == str(bridge_py)

    run_doc = read_deploy_status(layout.deploy_runs_dir / f"{_REL_B}.json")
    assert run_doc is not None
    assert run_doc["status"] == "active"
    assert run_doc["ok"] is True
    assert isinstance(run_doc["stage_timings"], dict)
    assert isinstance(run_doc["timings"], dict)
    assert isinstance(run_doc["downtime"], dict)


def _assert_rollback_parity(http: httpx.Client, base_url: str, auth: dict[str, str]) -> None:
    rb_resp = http.post(
        f"{base_url}{_ROLLBACK_PATH}",
        headers=auth,
        json={"include_bridges": False, "force": True},
    )
    assert rb_resp.status_code == 200
    rb_reply = RootActivateReply.model_validate_json(rb_resp.content)
    assert rb_reply.ok
    assert rb_reply.current_release == _REL_A
    assert rb_reply.previous_release == _REL_B


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
def test_rust_daemon_auth_schema_and_stop_start_parity(tmp_path: Path) -> None:
    binary = _ensure_release_binary()
    user_home, host_home, _meiva_home, agents_dir, layout = _setup_temp_home(tmp_path)
    port = _free_port()
    auth = {"Authorization": f"Bearer {_TOKEN}"}

    with (
        _run_daemon(
            binary,
            user_home=user_home,
            host_home=host_home,
            agents_dir=agents_dir,
            port=port,
        ) as base_url,
        httpx.Client(trust_env=False, timeout=10.0) as http,
        RootControlClient(client=http) as client,
    ):
        target = RootTarget(
            node=_NODE, base_url=base_url, token=_TOKEN, root_port=port, is_local=True
        )
        _assert_auth_and_schema(http, base_url, auth)
        _assert_status(http, client, target, base_url, auth)
        _assert_stop_and_start(http, client, target, base_url, auth, layout)

        (host_home / "meiva.token").chmod(0o644)
        refused = http.get(f"{base_url}{ROOT_STATUS_PATH}", headers=auth)
        assert refused.status_code == 503
        _ = RootErrorReply.model_validate_json(refused.content)


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
def test_rust_daemon_stage_activate_rollback_parity(tmp_path: Path) -> None:
    binary = _ensure_release_binary()
    user_home, host_home, meiva_home, agents_dir, layout = _setup_temp_home(tmp_path)
    port = _free_port()
    auth = {"Authorization": f"Bearer {_TOKEN}"}

    with (
        _run_daemon(
            binary,
            user_home=user_home,
            host_home=host_home,
            agents_dir=agents_dir,
            port=port,
        ) as base_url,
        httpx.Client(trust_env=False, timeout=10.0) as http,
        RootControlClient(client=http) as client,
    ):
        target = RootTarget(
            node=_NODE, base_url=base_url, token=_TOKEN, root_port=port, is_local=True
        )
        _assert_stage_parity(tmp_path, http, client, target, base_url, auth, layout)
        _assert_activate_parity(
            http, client, target, base_url, auth, meiva_home, agents_dir, layout
        )
        _assert_rollback_parity(http, base_url, auth)
